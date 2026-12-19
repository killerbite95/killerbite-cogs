"""Discord adapter for inhouse queues; decisions remain in QueueStore."""

import asyncio
import logging
import sqlite3

import discord
from redbot.core.i18n import Translator

from .inhouse_ui import QueueView, QueueManageView, PreferenceView, DuoSelectView, DuoInviteView, ReadyView, InhouseLobbyView, RankingView
from .queue_store import QueueError, LANES
from .match_store import MatchError

_ = Translator("Inhouses", __file__)
log = logging.getLogger("red.killerbite-cogs.inhouses_lol.inhouse")


class InhouseIntegration:
    async def _suspend_player(self, guild, user_id, actor_id, reason, duration_seconds):
        # Coordinate legacy Red Config mutations with new suspensions.
        async with self._locks[guild.id]:
            case = await self._identity_call(self.moderation.suspend, guild.id, user_id, actor_id, reason, duration_seconds)
        await self._inhouse_reconcile_suspension(guild, case)
        return case

    async def _can_moderate_target(self, guild, actor, member):
        if member.id == guild.owner_id or actor.id == member.id:
            return False
        if actor.id in self.bot.owner_ids:
            return True
        actor_member = guild.get_member(actor.id)
        if actor_member is None:
            return False
        if actor_member.guild_permissions.administrator:
            return True
        return actor_member.top_role > member.top_role

    async def _inhouse_reconcile_suspension(self, guild, case):
        queues = {item["queue_id"] for item in case["queues"]}
        for reservation in case["reservations"]:
            queues.add(reservation["queue_id"])
            await self._inhouse_redact_reservation(guild, reservation)
        for queue_id in queues:
            try:
                await self._refresh_inhouse_queue(guild, queue_id)
                await self._inhouse_try_reserve(guild, queue_id)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.exception("Could not reconcile queue after suspension")

    async def _inhouse_redact_reservation(self, guild, reference):
        if reference["notice_message_id"]:
            channel = guild.get_channel(reference["notice_channel_id"])
            if channel:
                try:
                    message = await channel.fetch_message(reference["notice_message_id"])
                    title = _("Ready check ended.") if reference["status"] == "started" else _("Ready check cancelled.")
                    embed = discord.Embed(title=title, colour=discord.Colour.dark_grey())
                    await message.edit(content=None, embed=embed, view=None)
                except discord.HTTPException:
                    log.exception("Could not redact cancelled ready check %s", reference["id"])
        if reference["lobby_thread_id"] and reference["lobby_message_id"]:
            try:
                thread = guild.get_thread(reference["lobby_thread_id"]) or await guild.fetch_channel(reference["lobby_thread_id"])
                reservation = await self._identity_call(self.queues.get_reservation, guild.id, reference["id"])
                lines = []
                for side in ("a", "b"):
                    lines.append(f"**{side.upper()}**")
                    lines.extend(f"{p['lane'].upper()} · " + (f"<@{p['user_id']}>" if p["user_id"] else "—") for p in reservation["players"] if p["side"] == side)
                embed = discord.Embed(title=_("Inhouse match #{id}").format(id=reference["match_id"]), description="\n".join(lines), colour=discord.Colour.blurple())
                message = await thread.fetch_message(reference["lobby_message_id"])
                await message.edit(embed=embed)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.exception("Could not redact inhouse lobby %s", reference["id"])

    async def _inhouse_ranking_embed(self, guild_id, scope_id, page):
        rows = await self._identity_call(self.ratings.leaderboard, guild_id, scope_id, 10, page * 10)
        lines = []
        for index, row in enumerate(rows, start=page * 10 + 1):
            winrate = 100 * row["wins"] / row["games"] if row["games"] else 0
            rank = {1: "🥇", 2: "🥈", 3: "🥉"}.get(index, f"**#{index}**")
            lane = row.get("last_lane")
            role = f" · {self.position_icon(lane)} {lane.upper()} (" + _("Last role") + ")" if lane else ""
            lines.append(f"{rank} <@{row['user_id']}> · **{row['rating']:.0f} MMR**\n{row['wins']}W / {row['losses']}L · {winrate:.0f}%{role}")
        embed = discord.Embed(title=_("🏆 Inhouse leaderboard"), description="\n\n".join(lines) or _("No competitive games yet."), colour=discord.Colour.gold())
        embed.set_footer(text=f"{'MMR global' if scope_id == 0 else f'MMR independiente · Cola #{scope_id}'} · Página {page + 1}")
        return embed

    async def inhouse_board_page(self, interaction, delta):
        async with self._inhouse_board_locks[(interaction.guild.id, interaction.message.id)]:
            try:
                board = await self._identity_call(self.ratings.board, interaction.guild.id, interaction.message.id, delta)
                embed = await self._inhouse_ranking_embed(interaction.guild.id, board["scope_id"], board["page"])
                await interaction.message.edit(embed=embed, view=RankingView(self))
            except (ValueError, sqlite3.Error, discord.HTTPException):
                log.exception("Could not update ranking board")

    async def _refresh_inhouse_boards(self, guild):
        failures = []
        for board in await self._identity_call(self.ratings.boards, guild.id):
            channel = guild.get_channel(board["channel_id"])
            if channel is None:
                failures.append(board["message_id"])
                continue
            async with self._inhouse_board_locks[(guild.id, board["message_id"])]:
                try:
                    state = await self._identity_call(self.ratings.board, guild.id, board["message_id"])
                    embed = await self._inhouse_ranking_embed(guild.id, state["scope_id"], state["page"])
                    message = await channel.fetch_message(board["message_id"])
                    await message.edit(embed=embed, view=RankingView(self))
                except (ValueError, sqlite3.Error, discord.HTTPException):
                    log.warning("Could not refresh ranking board %s", board["message_id"])
                    failures.append(board["message_id"])
        return failures

    async def _inhouse_result_embed(self, reservation):
        game = await self._identity_call(self.matches.get_match, reservation["guild_id"], reservation["match_id"])
        full = await self._identity_call(self.queues.get_reservation, reservation["guild_id"], reservation["id"])
        movements = await self._identity_call(self.ratings.game_movements, reservation["guild_id"], reservation["match_id"])
        by_user = {row["user_id"]: row for row in movements if row["user_id"] is not None}
        description = _("Result voided by staff.") if game["status"] == "void" else _("Winner: team {side}").format(side=(game["winner"] or "—").upper())
        embed = discord.Embed(title=_("🏆 Inhouse result #{id}").format(id=game["id"]), description=description, colour=discord.Colour.gold())
        for side in ("a", "b"):
            lines = []
            for player in full["players"]:
                if player["side"] != side:
                    continue
                user = player["user_id"]
                movement = by_user.get(user)
                suffix = f" · {movement['delta']:+.1f} → {movement['after']:.0f}" if movement else ""
                role = f"{self.position_icon(player['lane'])} {player['lane'].upper()}"
                lines.append(f"{role} · <@{user}>{suffix}" if user else f"{role} · —")
            colour_icon = "🔵" if side == game["blue_side"] else "🔴"
            embed.add_field(name=f"{colour_icon} " + _("Team {side}").format(side=side.upper()), value="\n".join(lines) or "—", inline=False)
        return embed

    async def _inhouse_announce_result(self, channel, reservation):
        guild, game_id = channel.guild, reservation["match_id"]
        self._schedule_voice(guild, game_id)
        failures = []
        async with self._inhouse_result_locks[(guild.id, game_id)]:
            try:
                revision = await self._identity_call(self.ratings.dirty_result, guild.id, game_id)
                embed = await self._inhouse_result_embed(reservation)
                saved = await self._identity_call(self.ratings.result_message, guild.id, game_id)
                message = None
                if saved and saved["channel_id"] == channel.id:
                    try:
                        message = await channel.fetch_message(saved["message_id"])
                    except discord.NotFound:
                        pass
                if message:
                    await message.edit(embed=embed)
                else:
                    message = await channel.send(embed=embed)
                    await self._identity_call(self.ratings.set_result_message, guild.id, game_id, channel.id, message.id)
                if revision is not None:
                    await self._identity_call(self.ratings.acknowledge_result, guild.id, game_id, revision)
            except (sqlite3.Error, discord.HTTPException):
                log.exception("Could not announce inhouse result %s", game_id)
                failures.append(game_id)
        failures.extend(await self._inhouse_refresh_later_results(guild, game_id))
        try:
            failures.extend(await self._refresh_inhouse_boards(guild))
        except sqlite3.Error:
            log.exception("Could not load inhouse ranking boards")
            failures.append(game_id)
        return failures

    async def _inhouse_refresh_later_results(self, guild, game_id):
        try:
            related = await self._identity_call(self.ratings.scope_result_messages, guild.id, game_id)
        except sqlite3.Error:
            log.exception("Could not load affected inhouse result messages")
            return [game_id]
        return await self._inhouse_refresh_saved_results(guild, related)

    async def _inhouse_refresh_saved_results(self, guild, related):
        failures = []
        for saved in related:
            async with self._inhouse_result_locks[(guild.id, saved["game_id"])]:
                try:
                    other = await self._identity_call(self.queues.reservation_by_match, guild.id, saved["game_id"])
                    thread = guild.get_thread(saved["channel_id"])
                    if thread is None:
                        thread = await guild.fetch_channel(saved["channel_id"])
                    if other and thread:
                        message = await thread.fetch_message(saved["message_id"])
                        await message.edit(embed=await self._inhouse_result_embed(other))
                        await self._identity_call(self.ratings.acknowledge_result, guild.id, saved["game_id"], saved["revision"])
                    else:
                        failures.append(saved["game_id"])
                except (sqlite3.Error, discord.HTTPException):
                    log.warning("Could not refresh later result %s", saved["game_id"])
                    failures.append(saved["game_id"])
        return failures

    async def _inhouse_recover_dirty_results(self, guild):
        pending = await self._identity_call(self.ratings.dirty_results, guild.id)
        await self._inhouse_refresh_saved_results(guild, pending)

    async def _inhouse_refresh_corrected_result(self, guild, game_id):
        reservation = await self._identity_call(self.queues.reservation_by_match, guild.id, game_id)
        lobby_failures = []
        if reservation and reservation["lobby_message_id"]:
            if not await self._inhouse_refresh_lobby(guild, reservation["id"]):
                lobby_failures.append(game_id)
        thread = guild.get_thread(reservation["lobby_thread_id"]) if reservation and reservation["lobby_thread_id"] else None
        if thread is None and reservation and reservation["lobby_thread_id"]:
            try:
                thread = await guild.fetch_channel(reservation["lobby_thread_id"])
            except discord.HTTPException:
                log.warning("Could not find corrected result lobby %s", game_id)
        if thread:
            return lobby_failures + await self._inhouse_announce_result(thread, reservation)
        else:
            failures = await self._inhouse_refresh_later_results(guild, game_id)
            failures.extend(await self._refresh_inhouse_boards(guild))
            if reservation and reservation["lobby_thread_id"]:
                failures.append(game_id)
            return lobby_failures + failures

    async def _inhouse_queue_embed(self, guild_id, queue_id):
        queue = await self._identity_call(self.queues.get_queue, guild_id, queue_id)
        entries = queue["entries"]
        mmr = await self._identity_call(self.ratings.matchmaking_snapshot, guild_id, queue_id, [p["user_id"] for p in entries])
        effective_open = bool(queue["enabled"] and not queue['suspended'] and queue["schedule_open"])
        status = "⚪ CERRADA" if not queue['enabled'] else "🟡 SUSPENDIDA" if queue['suspended'] else "🟢 ABIERTA" if effective_open else "🔵 PROGRAMADA · fuera de horario"
        title = _("Inhouse · {name}").format(name=queue["name"])
        color = discord.Colour.green() if effective_open else (discord.Colour.dark_grey() if not queue['enabled'] else discord.Colour.gold() if queue['suspended'] else discord.Colour.blurple())
        embed = discord.Embed(title=title, colour=color)
        progress = f"Jugadores: {len(entries)}/10" if len(entries) <= 10 else f"Jugadores: {len(entries)} en espera · 10/10"
        embed.description = f"**{status}** · Cola #{queue_id}\n**{progress}** · " + (f"Faltan {10 - len(entries)} plazas" if len(entries) < 10 else "Buscando equipos compatibles")
        if queue["min_mmr"] is not None or queue["max_mmr"] is not None:
            minimum = str(queue["min_mmr"]) if queue["min_mmr"] is not None else "sin mínimo"
            maximum = str(queue["max_mmr"]) if queue["max_mmr"] is not None else "sin máximo"
            embed.description += f"\nMMR permitido: {minimum} – {maximum}"
        if queue["test_mode"]:
            embed.description += "\n" + _("Test mode · excluded from profiles")
        if queue["schedule"]:
            schedule = queue["schedule"]
            start, end = schedule["start_minute"], schedule["end_minute"]
            days = ", ".join(name for day, name in enumerate(("L", "M", "X", "J", "V", "S", "D")) if schedule["weekdays"] & (1 << day))
            embed.description += f"\nHorario: {days} · {start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d} ({schedule['timezone']})"
        lines = []
        for item in entries[:15]:
            prefs = [f"{self.position_icon(item['primary_lane'])} {item['primary_lane'].upper()}"] if item["primary_lane"] else []
            if item["secondary_lane"]:
                prefs.append(f"{self.position_icon(item['secondary_lane'])} {item['secondary_lane'].upper()}")
            if item["fill"]:
                prefs.append(f"{self.position_icon('fill')} " + _("Any position"))
            duo = " 👥 Dúo" if item["duo_id"] else ""
            if item["duo_id"] and not any(p["user_id"] == item["duo_id"] for p in entries):
                duo = " ⏳ " + _("waiting for duo")
            line = f"<@{item['user_id']}> · {mmr['ratings'][item['user_id']]:.0f} MMR · {' / '.join(prefs)}{duo}"
            if sum(len(value) + 1 for value in lines) + len(line) > 940:
                break
            lines.append(line)
        if len(entries) > len(lines):
            lines.append(_("And {count} more players.").format(count=len(entries) - len(lines)))
        embed.add_field(name="👥 Jugadores en espera", value="\n".join(lines) or "Todavía no hay jugadores.", inline=False)
        missing = []
        for lane in LANES:
            eligible = sum(item["primary_lane"] == lane or item["secondary_lane"] == lane or item["fill"] for item in entries)
            if eligible < 2:
                missing.append(f"{self.position_icon(lane)} {lane.upper()} {2 - eligible}")
        if len(entries) < 10:
            reason = f"Faltan {10 - len(entries)} jugadores para una partida."
        else:
            reason = _("Waiting for a compatible 5v5; positions or duos may conflict.")
        if missing:
            reason += "\nPosiciones con menos de dos candidatos: " + " · ".join(missing)
        flexible = sum(bool(item['fill']) for item in entries)
        if flexible:
            reason += f"\n{flexible} {'jugador acepta' if flexible == 1 else 'jugadores aceptan'} cualquier posición."
        embed.add_field(name="🎮 Progreso", value=reason, inline=False)
        embed.add_field(name="⚙️ Configuración", value=f"Tiempo para confirmar una partida: {queue['ready_seconds']} s · MMR {'independiente' if mmr['scope'] else 'global'}", inline=False)
        embed.set_footer(text="Elige una posición o usa Unirse a la cola para configurar tus preferencias.")
        return queue, embed

    async def _refresh_inhouse_queue(self, guild, queue_id):
        async with self._inhouse_locks[(guild.id, queue_id)]:
            queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
            channel = guild.get_channel(queue["channel_id"])
            if not channel or not queue["message_id"]:
                return False
            try:
                message = await channel.fetch_message(queue["message_id"])
                await message.edit(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"] and not queue["suspended"] and queue["schedule_open"]), allow_duo=bool(queue["allow_duo"]), scheduled=bool(queue["enabled"] and not queue["suspended"] and not queue["schedule_open"]), suspended=bool(queue["enabled"] and queue["suspended"])))
                return True
            except discord.HTTPException:
                log.warning("Could not refresh inhouse queue %s", queue_id)
                return False

    async def inhouse_setup_confirm(self, interaction, channel_id, name, seconds, test_mode, allow_duo=True, allow_fill=True, allow_secondary=True):
        if not (interaction.user.guild_permissions.manage_guild or await self.bot.is_admin(interaction.user)):
            await interaction.followup.send(_("Only admins can manage queues."), ephemeral=True)
            return
        channel = interaction.guild.get_channel(channel_id)
        if channel is None:
            await interaction.followup.send(_("Queue channel not found."), ephemeral=True)
            return
        try:
            queue_id = await self._inhouse_create_queue(interaction.guild, channel, name, seconds, test_mode, interaction.user.id, allow_duo, allow_fill, allow_secondary)
            await interaction.followup.send(_("Queue #{id} created.").format(id=queue_id), ephemeral=True)
        except (QueueError, sqlite3.Error, discord.HTTPException):
            log.exception("Could not create inhouse queue")
            await interaction.followup.send(_("Could not create the queue. Check permissions."), ephemeral=True)

    async def _inhouse_create_queue(self, guild, channel, name, seconds, test_mode, actor_id, allow_duo=True, allow_fill=True, allow_secondary=True):
        queue_id, message = None, None
        try:
            queue_id = await self._identity_call(self.queues.create_queue, guild.id, name, channel.id, seconds, test_mode, actor_id, allow_duo, allow_fill, allow_secondary)
            queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
            message = await channel.send(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"] and not queue["suspended"] and queue["schedule_open"]), allow_duo=bool(queue["allow_duo"]), scheduled=bool(queue["enabled"] and not queue["suspended"] and not queue["schedule_open"]), suspended=bool(queue["enabled"] and queue["suspended"])))
            await self._identity_call(self.queues.set_message, guild.id, queue_id, message.id)
            return queue_id
        except (QueueError, sqlite3.Error, discord.HTTPException):
            if queue_id is not None:
                try:
                    await self._identity_call(self.queues.configure, guild.id, queue_id, False)
                except (QueueError, sqlite3.Error):
                    log.exception("Could not disable incomplete queue")
            if message:
                try:
                    await message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable incomplete queue message")
            raise

    async def _inhouse_configure_queue(self, guild, queue_id, enabled, ready_seconds, cancel_pending, actor_id, expected_enabled=None, expected_ready_seconds=None, expected_config_revision=None):
        cancelled = await self._identity_call(self.queues.configure, guild.id, queue_id, enabled, ready_seconds, cancel_pending, actor_id, expected_enabled, expected_ready_seconds, expected_config_revision)
        failures = []
        for reservation in cancelled:
            channel = guild.get_channel(reservation["notice_channel_id"]) if reservation["notice_channel_id"] else None
            if channel and reservation["notice_message_id"]:
                try:
                    message = await channel.fetch_message(reservation["notice_message_id"])
                    await message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable cancelled ready check")
                    failures.append(reservation["id"])
            elif reservation["notice_message_id"]:
                failures.append(reservation["id"])
        try:
            if not await self._refresh_inhouse_queue(guild, queue_id):
                failures.append(queue_id)
        except (QueueError, sqlite3.Error, discord.HTTPException):
            log.warning("Queue settings saved but the public panel could not be updated")
            failures.append(queue_id)
        if enabled:
            try:
                await self._inhouse_try_reserve(guild, queue_id)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.exception("Queue settings saved but matchmaking could not be restarted")
                failures.append(queue_id)
        return failures

    async def _inhouse_delete_queue(self, guild, queue_id, actor_id):
        async with self._inhouse_locks[(guild.id, queue_id)]:
            data = await self._identity_call(self.queues.delete_queue, guild.id, queue_id, actor_id)
            queue = data["queue"]
            failures = []
            channel = guild.get_channel(queue["channel_id"])
            if queue["message_id"]:
                try:
                    if channel is None:
                        raise QueueError("Queue channel not found")
                    message = await channel.fetch_message(queue["message_id"])
                    try:
                        await message.delete()
                    except discord.NotFound:
                        pass
                    except discord.HTTPException:
                        await message.edit(content="Esta cola ha sido eliminada.", embed=None, view=None)
                except discord.NotFound:
                    pass
                except (discord.HTTPException, QueueError):
                    log.warning("Could not remove queue panel %s", queue_id)
                    failures.append("panel")
            for item in data["ready"] + data["invites"]:
                message_id = item.get("notice_message_id")
                channel_id = item.get("notice_channel_id") or queue["channel_id"]
                if not message_id:
                    continue
                notice_channel = guild.get_channel(channel_id)
                try:
                    if notice_channel is None:
                        raise QueueError("Notice channel not found")
                    notice = await notice_channel.fetch_message(message_id)
                    await notice.edit(view=None)
                except discord.NotFound:
                    pass
                except (discord.HTTPException, QueueError):
                    log.warning("Could not disable queue notice %s", message_id)
                    failures.append("notice")
            return failures

    async def _inhouse_restore_queue(self, guild, queue_id):
        async with self._inhouse_locks[(guild.id, queue_id)]:
            message = None
            try:
                queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
                channel = guild.get_channel(queue["channel_id"])
                if channel is None:
                    raise QueueError("Queue channel not found")
                view = QueueView(self, enabled=bool(queue["enabled"] and not queue["suspended"] and queue["schedule_open"]), allow_duo=bool(queue["allow_duo"]), scheduled=bool(queue["enabled"] and not queue["suspended"] and not queue["schedule_open"]), suspended=bool(queue["enabled"] and queue["suspended"]))
                if queue['message_id']:
                    try:
                        current = await channel.fetch_message(queue['message_id'])
                    except discord.NotFound:
                        current = None
                    if current is not None:
                        await current.edit(embed=embed, view=view)
                        return current.id
                message = await channel.send(embed=embed, view=view)
                await self._identity_call(self.queues.restore_message, guild.id, queue_id, queue['channel_id'], queue['message_id'], message.id)
                return message.id
            except (QueueError, sqlite3.Error, discord.HTTPException):
                if message:
                    try:
                        await message.edit(view=None)
                    except discord.HTTPException:
                        log.warning("Could not disable unbound queue message")
                raise

    async def _inhouse_move_queue(self, guild, queue_id, target, actor_id):
        async with self._inhouse_locks[(guild.id, queue_id)]:
            return await self._inhouse_move_queue_locked(guild, queue_id, target, actor_id)

    async def _inhouse_move_queue_locked(self, guild, queue_id, target, actor_id):
        queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
        message = await target.send(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"] and not queue["suspended"] and queue["schedule_open"]), allow_duo=bool(queue["allow_duo"]), scheduled=bool(queue["enabled"] and not queue["suspended"] and not queue["schedule_open"]), suspended=bool(queue["enabled"] and queue["suspended"])))
        try:
            await self._identity_call(self.queues.move_message, guild.id, queue_id, queue["channel_id"], queue["message_id"], target.id, message.id, actor_id)
        except (QueueError, sqlite3.Error):
            try:
                await message.edit(view=None)
            except discord.HTTPException:
                log.warning("Could not disable unbound queue message")
            raise
        old_channel = guild.get_channel(queue["channel_id"])
        if old_channel and queue["message_id"]:
            try:
                previous = await old_channel.fetch_message(queue["message_id"])
                await previous.edit(view=None)
            except discord.HTTPException:
                log.warning("Could not disable previous queue message")
        return message.id

    async def inhouse_preferences(self, interaction):
        if interaction.guild is None:
            await interaction.response.send_message(_("This only works in a server."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
        except sqlite3.Error:
            await interaction.followup.send(content=_("Could not update the queue."), ephemeral=True)
            return
        if not queue_id:
            await interaction.followup.send(_("Queue not found."), ephemeral=True)
            return
        try:
            queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
        except (QueueError, sqlite3.Error):
            await interaction.followup.send(_("Queue not found."), ephemeral=True)
            return
        if not queue["enabled"]:
            await interaction.followup.send(_("Queue is closed"), ephemeral=True)
            return
        if queue['suspended']:
            await interaction.followup.send(_("Queue is suspended"), ephemeral=True)
            return
        if not queue["schedule_open"]:
            await interaction.followup.send(_("Queue is outside its scheduled hours"), ephemeral=True)
            return
        try:
            active = await self._identity_call(self.queues.player_reservations, interaction.guild.id, interaction.user.id)
        except sqlite3.Error:
            await interaction.followup.send(content=_("Could not update the queue."), ephemeral=True)
            return
        if active:
            await self.inhouse_my_status(interaction)
            return
        current = next((row for row in queue['entries'] if row['user_id'] == interaction.user.id), None)
        message = "Cambia tus posiciones." if current else "Elige tu posición principal y, si quieres, una secundaria."
        if not queue['allow_fill']:
            message += " Cualquier posición está desactivado."
        if not queue['allow_secondary']:
            message += " Esta cola no admite posición secundaria."
        if queue['role_rules']:
            message += " Algunas posiciones requieren roles de Discord; Cualquier posición exige cumplir todos los requisitos."
        if queue['min_mmr'] is not None or queue['max_mmr'] is not None:
            message += f" MMR permitido: {queue['min_mmr'] if queue['min_mmr'] is not None else 'sin mínimo'}–{queue['max_mmr'] if queue['max_mmr'] is not None else 'sin máximo'}."
        await interaction.followup.send(content=message, view=PreferenceView(self, queue_id, interaction.user.id, allow_fill=bool(queue["allow_fill"]), allow_secondary=bool(queue["allow_secondary"]), current=current), ephemeral=True)

    async def inhouse_my_status(self, interaction):
        try:
            if interaction.guild is None or interaction.message is None:
                raise QueueError("Queue not found")
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
            if queue_id is None:
                raise QueueError("Queue not found")
            rows = await self._identity_call(self.queues.player_reservations, interaction.guild.id, interaction.user.id)
            if rows:
                item = rows[0]
                if item['status'] == 'ready':
                    if item['notice_channel_id'] and item['notice_message_id']:
                        url = f"https://discord.com/channels/{interaction.guild.id}/{item['notice_channel_id']}/{item['notice_message_id']}"
                        text = f"Tienes una confirmación pendiente: [Ver ready check]({url})."
                    else:
                        text = f"Tienes una confirmación pendiente. Usa `/inhouse ready {item['id']}`."
                elif item['lobby_thread_id']:
                    text = f"Tienes una partida activa: abrir lobby <#{item['lobby_thread_id']}>."
                else:
                    text = f"Tu partida está activa. Usa `/inhouse lobby {item['id']}` para recuperar el lobby."
            else:
                queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
                player = next((entry for entry in queue['entries'] if entry['user_id'] == interaction.user.id), None)
                if player:
                    positions = [lane.upper() for lane in (player['primary_lane'], player['secondary_lane']) if lane]
                    if player['fill']:
                        positions.append("Cualquier posición")
                    text = "Estás en esta cola: " + " / ".join(positions) + ". Puedes cambiar posiciones o salir desde el panel."
                else:
                    text = "No estás en esta cola. Elige una posición o pulsa Unirse a la cola."
            await interaction.followup.send(content=text, ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(content=_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def inhouse_manage_panel(self, interaction):
        if interaction.guild is None or not (interaction.user.guild_permissions.manage_guild or await self.bot.is_admin(interaction.user)):
            await interaction.response.send_message(_("Only admins can manage queues."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
            if queue_id is None:
                raise QueueError("Queue not found")
            await self._inhouse_send_manage_panel(interaction, queue_id)
        except (QueueError, sqlite3.Error):
            await interaction.followup.send(content="No se pudo abrir la administración de la cola.", ephemeral=True)

    async def _inhouse_send_manage_panel(self, interaction, queue_id):
        embed, view = await self._inhouse_build_manage_panel(interaction.guild.id, queue_id, interaction.user.id)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def _inhouse_build_manage_panel(self, guild_id, queue_id, user_id):
        queue = await self._identity_call(self.queues.get_queue, guild_id, queue_id)
        settings = await self._identity_call(self.ratings.current_settings, guild_id, 0, queue_id)
        if settings['independent']:
            settings = await self._identity_call(self.ratings.current_settings, guild_id, queue_id, queue_id)
        state = "Cerrada" if not queue['enabled'] else "Suspendida" if queue['suspended'] else "Abierta" if queue['schedule_open'] else "Programada"
        scope = "Independiente" if settings["independent"] else "Global"
        test = "activado" if queue["test_mode"] else "desactivado"
        toggle = lambda value: "sí" if value else "no"
        limits = f"{queue['min_mmr'] if queue['min_mmr'] is not None else 'sin mínimo'} – {queue['max_mmr'] if queue['max_mmr'] is not None else 'sin máximo'}"
        schedule_state = "abierto" if queue["schedule_open"] else "fuera de horario"
        accepts = queue['enabled'] and not queue['suspended'] and queue['schedule_open']
        embed = discord.Embed(title=f"⚙️ Administrar cola #{queue_id}", description=discord.utils.escape_markdown(queue["name"]), colour=discord.Colour.blurple())
        embed.add_field(name="🎮 Estado", value=f"Estado: **{state.upper()}** · Canal: <#{queue['channel_id']}>\nJugadores: {len(queue['entries'] )}/10 · Nuevas inscripciones: {toggle(accepts)}\nConfirmaciones pendientes: {queue['ready_count']}", inline=False)
        embed.add_field(name="⏱️ Tiempo para confirmar una partida", value=f"**{queue['ready_seconds']} segundos**. Cuando se forme una partida, los jugadores tendrán este tiempo para aceptar. No controla cuánto permanece abierta la cola.", inline=False)
        embed.add_field(name="🏆 Configuración", value=f"MMR: {scope} · Límites: {limits}\nDúos: {toggle(queue['allow_duo'])} · Fill: {toggle(queue['allow_fill'])} · Posición secundaria: {toggle(queue['allow_secondary'])}\nHorario: {schedule_state if queue['schedule'] else 'siempre disponible'} · Prueba: {test}\nRating: inicial {settings['initial']}, K {settings['k']}", inline=False)
        role_text = " · ".join(f"{name.upper()}: <@&{role_id}>" for name, role_id in queue['role_rules'].items()) or "Sin restricciones"
        embed.add_field(name="🔒 Roles requeridos", value=role_text, inline=False)
        embed.add_field(name="📋 Información del lobby", value=queue['lobby_info'].replace('@', '@\u200b') or "Sin instrucciones", inline=False)
        embed.set_footer(text="MMR y roles se comprueban al entrar o cambiar posiciones. El modo de prueba no modifica el MMR.")
        view = QueueManageView(self, guild_id, queue_id, user_id, queue["enabled"], settings["independent"], queue["test_mode"], queue["ready_seconds"], queue["allow_duo"], queue["allow_fill"], queue["allow_secondary"], queue["min_mmr"], queue["max_mmr"], queue["schedule"], queue['lobby_info'], queue['suspended'], queue['config_revision'])
        return embed, view

    async def inhouse_manage_action(self, interaction, queue_id, action, enabled, expected_revision=None):
        if not interaction.guild or not (interaction.user.guild_permissions.manage_guild or await self.bot.is_admin(interaction.user)):
            await interaction.followup.send(content="Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        saved = False
        try:
            if action == "queue":
                failures = await self._inhouse_configure_queue(interaction.guild, queue_id, enabled, None, True, interaction.user.id, None, None, expected_revision)
                saved = True
            elif action == "suspend_queue":
                await self._identity_call(self.queues.set_suspended, interaction.guild.id, queue_id, enabled, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
                queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
                if not enabled and queue['enabled'] and queue['schedule_open']:
                    try:
                        await self._inhouse_try_reserve(interaction.guild, queue_id)
                    except (QueueError, sqlite3.Error, discord.HTTPException):
                        log.warning("Could not restart matchmaking after resuming queue")
                        failures.append(queue_id)
            elif action == "scope":
                await self._identity_call(self.ratings.set_queue_scope, interaction.guild.id, queue_id, enabled, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
            elif action == "test":
                await self._identity_call(self.queues.set_test_mode, interaction.guild.id, queue_id, enabled, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
            elif action == "timeout":
                failures = await self._inhouse_configure_queue(interaction.guild, queue_id, None, enabled, True, interaction.user.id, None, None, expected_revision)
                saved = True
            elif action == "mmr_limits":
                minimum, maximum = enabled
                await self._identity_call(self.queues.set_mmr_limits, interaction.guild.id, queue_id, minimum, maximum, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
            elif action == "schedule":
                weekdays, start_minute, end_minute, zone = enabled
                await self._identity_call(self.queues.set_schedule, interaction.guild.id, queue_id, weekdays, start_minute, end_minute, zone, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
                try:
                    await self._inhouse_try_reserve(interaction.guild, queue_id)
                except (QueueError, sqlite3.Error, discord.HTTPException):
                    log.warning("Could not restart matchmaking after updating the schedule")
                    failures.append(queue_id)
            elif action == "role":
                scope, role_id = enabled
                if role_id is not None and interaction.guild.get_role(role_id) is None:
                    raise QueueError("Discord role not found in this server")
                await self._identity_call(self.queues.set_required_role, interaction.guild.id, queue_id, scope, role_id, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
            elif action == "lobby_info":
                await self._identity_call(self.queues.set_lobby_info, interaction.guild.id, queue_id, enabled, interaction.user.id, expected_revision)
                saved = True
                failures = []
            elif action in ("duo", "fill", "secondary"):
                expired = await self._identity_call(self.queues.set_queue_feature, interaction.guild.id, queue_id, action, enabled, interaction.user.id, expected_revision)
                saved = True
                failures = [] if await self._refresh_inhouse_queue(interaction.guild, queue_id) else [queue_id]
                if expired:
                    queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
                    channel = interaction.guild.get_channel(queue["channel_id"])
                    for invite in expired:
                        if invite["notice_message_id"]:
                            try:
                                if channel is None:
                                    raise QueueError("Queue channel not found")
                                message = await channel.fetch_message(invite["notice_message_id"])
                                await message.edit(view=None)
                            except discord.NotFound:
                                pass
                            except (discord.HTTPException, QueueError):
                                failures.append(invite["id"])
            else:
                raise QueueError("Unknown queue action")
            if failures:
                await interaction.followup.send(content="Cambio guardado, pero no se pudieron actualizar algunos mensajes de Discord.", ephemeral=True)
            elif action == "queue":
                queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
                text = "✓ Cola cerrada." if not enabled else "✓ Cola habilitada; continúa suspendida." if queue['suspended'] else "✓ Cola reabierta."
                await interaction.followup.send(content=text, ephemeral=True)
            elif action == "suspend_queue":
                await interaction.followup.send(content="✓ Cola suspendida." if enabled else "✓ Suspensión retirada.", ephemeral=True)
            previous = getattr(interaction, "message", None)
            if previous is not None:
                try:
                    await previous.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable the previous queue settings panel")
            await self._inhouse_send_manage_panel(interaction, queue_id)
        except QueueError as exc:
            message = "Cambio guardado, pero no se pudo actualizar Discord." if saved else "Esta cola ya no existe o ha sido eliminada. Actualiza el panel para continuar." if str(exc) == 'Queue not found' else "La configuración cambió. Actualiza el panel para continuar." if str(exc) == 'Queue settings changed; refresh the panel' else _(str(exc))
            await interaction.followup.send(content=message, ephemeral=True)
        except ValueError as exc:
            message = "Cambio guardado, pero no se pudo actualizar Discord." if saved else "Esta cola ya no existe o ha sido eliminada. Actualiza el panel para continuar." if str(exc) == 'Queue not found' else "La configuración cambió. Actualiza el panel para continuar." if str(exc) == 'Queue settings changed; refresh the panel' else "No se pudo actualizar la cola."
            await interaction.followup.send(content=message, ephemeral=True)
        except (sqlite3.Error, discord.HTTPException):
            log.warning("Could not update inhouse queue %s", queue_id)
            message = "Cambio guardado, pero no se pudo actualizar Discord." if saved else "No se pudo actualizar la cola."
            await interaction.followup.send(content=message, ephemeral=True)

    async def inhouse_confirm_queue_action(self, interaction, queue_id, action, desired, expected, revision=None):
        if not (interaction.user.guild_permissions.manage_guild or await self.bot.is_admin(interaction.user)):
            await interaction.followup.send(content="Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        try:
            if action == 'queue':
                failures = await self._inhouse_configure_queue(interaction.guild, queue_id, desired, None, True, interaction.user.id, expected, None, revision)
                text = f"La cola #{queue_id} se ha {'abierto' if desired else 'cerrado'} correctamente."
                if desired:
                    queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
                    if queue['suspended']:
                        text += " Permanece suspendida."
                    elif not queue['schedule_open']:
                        text += " No admite inscripciones hasta su horario."
            elif action == 'timeout':
                failures = await self._inhouse_configure_queue(interaction.guild, queue_id, None, desired, True, interaction.user.id, None, expected, revision)
                text = f"El tiempo para confirmar una partida se ha cambiado a {desired} segundos."
            else:
                raise QueueError("Unknown queue action")
            if failures:
                text += " El cambio está guardado, pero no se pudieron actualizar algunos mensajes de Discord."
            await interaction.followup.send(content=text, ephemeral=True)
            await self._inhouse_send_manage_panel(interaction, queue_id)
        except QueueError as exc:
            message = "Esta cola ya no existe o ha sido eliminada. Actualiza el panel para continuar." if str(exc) == 'Queue not found' else "La configuración cambió. Actualiza el panel para continuar." if str(exc) == 'Queue settings changed; refresh the panel' else _(str(exc))
            await interaction.followup.send(content=message, ephemeral=True)
        except (sqlite3.Error, discord.HTTPException):
            log.warning("Could not apply confirmed queue action %s", action)
            await interaction.followup.send(content="No se pudo completar o mostrar la acción. Revisa el estado de la cola.", ephemeral=True)

    async def inhouse_refresh_admin_panel(self, interaction, queue_id):
        try:
            refreshed = await self._refresh_inhouse_queue(interaction.guild, queue_id)
            if not refreshed:
                await interaction.followup.send(content="No se pudo actualizar el panel público de Discord. La cola conserva su estado.", ephemeral=True)
            await self._inhouse_send_manage_panel(interaction, queue_id)
        except QueueError:
            await interaction.followup.send(content="Esta cola ya no existe o ha sido eliminada. Actualiza el panel para continuar.", ephemeral=True)
        except (sqlite3.Error, discord.HTTPException):
            await interaction.followup.send(content="No se pudo actualizar el panel. Inténtalo de nuevo.", ephemeral=True)

    async def inhouse_join_interaction(self, interaction, queue_id, primary, secondary, fill):
        try:
            roles = getattr(interaction.user, 'roles', None)
            await self._identity_call(self.queues.join, interaction.guild.id, queue_id, interaction.user.id, primary, secondary, fill, None, False, tuple(role.id for role in roles) if roles is not None else None)
            try:
                refreshed = await self._refresh_inhouse_queue(interaction.guild, queue_id)
                await self._inhouse_try_reserve(interaction.guild, queue_id)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.warning("Could not reconcile queue after saving preferences")
                refreshed = False
            positions = [lane.upper() for lane in (primary, secondary) if lane]
            if fill:
                positions.append("Cualquier posición")
            text = "✓ Preferencias guardadas: " + " / ".join(positions)
            if not refreshed:
                text += ". No se pudo actualizar el panel de Discord."
            await interaction.followup.send(content=text, ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def inhouse_quick_join(self, interaction, lane):
        try:
            if interaction.guild is None or interaction.message is None:
                raise QueueError("Queue not found")
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
            if queue_id is None:
                raise QueueError("Queue not found")
            roles = getattr(interaction.user, 'roles', None)
            await self._identity_call(self.queues.join, interaction.guild.id, queue_id, interaction.user.id, lane, None, False, None, True, tuple(role.id for role in roles) if roles is not None else None)
            try:
                refreshed = await self._refresh_inhouse_queue(interaction.guild, queue_id)
                await self._inhouse_try_reserve(interaction.guild, queue_id)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.warning("Could not reconcile queue after quick join")
                refreshed = False
            text = "✓ Posición principal guardada: " + lane.upper() + "."
            if not refreshed:
                text += " No se pudo actualizar el panel de Discord."
            await interaction.followup.send(content=text, ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def inhouse_leave_interaction(self, interaction):
        try:
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
            if not queue_id:
                raise QueueError("Queue not found")
            await self._identity_call(self.queues.leave, interaction.guild.id, queue_id, interaction.user.id)
            try:
                refreshed = await self._refresh_inhouse_queue(interaction.guild, queue_id)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.warning("Could not refresh queue after player left")
                refreshed = False
            await interaction.followup.send(content="✓ Has salido de la cola." + (" No se pudo actualizar el panel de Discord." if not refreshed else ""), ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def inhouse_duo_panel(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
        if not queue_id:
            await interaction.followup.send(_("Queue not found."), ephemeral=True)
            return
        try:
            queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
        except (QueueError, sqlite3.Error):
            await interaction.followup.send(_("Queue not found."), ephemeral=True)
            return
        if not queue["enabled"]:
            await interaction.followup.send(_("Queue is closed"), ephemeral=True)
            return
        if queue['suspended']:
            await interaction.followup.send(_("Queue is suspended"), ephemeral=True)
            return
        if not queue["schedule_open"]:
            await interaction.followup.send(_("Queue is outside its scheduled hours"), ephemeral=True)
            return
        await interaction.followup.send(_("Choose a player already waiting in this queue."), view=DuoSelectView(self, queue_id, interaction.user.id), ephemeral=True)

    async def inhouse_disband_interaction(self, interaction):
        try:
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
            if not queue_id:
                raise QueueError("Queue not found")
            await self._identity_call(self.queues.dissolve_duo, interaction.guild.id, queue_id, interaction.user.id)
            await self._refresh_inhouse_queue(interaction.guild, queue_id)
            await self._inhouse_try_reserve(interaction.guild, queue_id)
            await interaction.followup.send(_("Duo dissolved; you are waiting alone."), ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def _inhouse_remove_player(self, guild, queue_id, user_id, actor_id):
        result = await self._identity_call(self.queues.remove_player, guild.id, queue_id, user_id, actor_id)
        failures = []
        notices = [(item['notice_message_id'], result['channel_id'], False) for item in result['invites']]
        reservation = result['reservation']
        if reservation:
            notices.append((reservation['notice_message_id'], reservation['notice_channel_id'], True))
        for message_id, channel_id, is_ready in notices:
            if not message_id:
                continue
            channel = guild.get_channel(channel_id) if channel_id else None
            try:
                if channel is None:
                    raise QueueError("Queue channel not found")
                message = await channel.fetch_message(message_id)
                if is_ready:
                    embed = discord.Embed(title=_("Ready check cancelled."), colour=discord.Colour.dark_grey())
                    await message.edit(content=None, embed=embed, view=None)
                else:
                    await message.edit(view=None)
            except discord.NotFound:
                pass
            except (discord.HTTPException, QueueError):
                failures.append(message_id)
                log.warning("Could not disable queue notice %s", message_id)
        try:
            if not await self._refresh_inhouse_queue(guild, queue_id):
                failures.append(queue_id)
            await self._inhouse_try_reserve(guild, queue_id)
        except (QueueError, sqlite3.Error, discord.HTTPException):
            log.warning("Could not refresh queue after removing a player")
            failures.append(queue_id)
        return failures

    async def inhouse_remove_player_interaction(self, interaction, queue_id, user_id):
        if not (interaction.user.guild_permissions.manage_guild or await self.bot.is_admin(interaction.user)):
            await interaction.followup.send(content=_("Only admins can manage queues."), ephemeral=True)
            return
        try:
            failures = await self._inhouse_remove_player(interaction.guild, queue_id, user_id, interaction.user.id)
            message = "Jugador retirado de la cola."
            if failures:
                message += " No se pudieron actualizar algunos mensajes de Discord."
            await interaction.followup.send(content=message, ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(content=_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def inhouse_invite_interaction(self, interaction, queue_id, player):
        try:
            invite_id = await self._identity_call(self.queues.invite, interaction.guild.id, queue_id, interaction.user.id, player.id)
            queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
            channel = interaction.guild.get_channel(queue["channel_id"])
            if channel is None:
                raise QueueError("Queue channel not found")
            message = await channel.send(_("{player}, {inviter} invited you to duo.").format(player=player.mention, inviter=interaction.user.mention), view=DuoInviteView(self))
            await self._identity_call(self.queues.set_invite_notice, interaction.guild.id, invite_id, message.id)
            await interaction.followup.send(content="✓ Invitación enviada.", ephemeral=True)
        except (QueueError, sqlite3.Error, discord.HTTPException) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not send the duo invitation."), ephemeral=True)

    async def inhouse_duo_response(self, interaction, accept):
        try:
            invite = await self._identity_call(self.queues.invite_by_notice, interaction.guild.id, interaction.message.id)
            if not invite:
                raise QueueError("Duo invitation is not available")
            await self._identity_call(self.queues.respond_invite, interaction.guild.id, invite["id"], interaction.user.id, accept)
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                log.warning("Could not disable duo invitation")
            await self._refresh_inhouse_queue(interaction.guild, invite["queue_id"])
            if accept:
                await self._inhouse_try_reserve(interaction.guild, invite["queue_id"])
            await interaction.followup.send(_("Duo invitation updated."), ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def _inhouse_publish_ready(self, guild, reservation_id):
        reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation_id)
        if reservation["status"] != "ready":
            return
        queue = await self._identity_call(self.queues.get_queue, guild.id, reservation["queue_id"])
        channel = guild.get_channel(queue["channel_id"])
        if channel is None:
            raise QueueError("Queue channel not found")
        players = " ".join(f"<@{p['user_id']}>" for p in reservation["players"] if p["user_id"])
        embed = discord.Embed(title=_("Ready check #{id}").format(id=reservation_id),
                              description=_("{players}\nConfirm before <t:{deadline}:R>.").format(players=players, deadline=reservation["expires_at"]), colour=discord.Colour.gold())
        message = await channel.send(embed=embed, view=ReadyView(self))
        try:
            await self._identity_call(self.queues.set_notice, guild.id, reservation_id, channel.id, message.id)
        except (QueueError, sqlite3.Error):
            try:
                await message.edit(view=None)
            except discord.HTTPException:
                log.warning("Could not disable unbound ready check")
            raise

    async def _inhouse_try_reserve(self, guild, queue_id):
        queue = await self._identity_call(self.queues.get_queue, guild.id, queue_id)
        if not queue["enabled"] or queue['suspended'] or not queue["schedule_open"]:
            return None
        reservation_id = await self._identity_call(self.queues.reserve, guild.id, queue_id)
        if reservation_id:
            await self._refresh_inhouse_queue(guild, queue_id)
            try:
                await self._inhouse_publish_ready(guild, reservation_id)
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.exception("Ready check exists but its notice could not be published")
        return reservation_id

    async def _inhouse_apply_ready(self, guild, reservation_id, user_id, accept):
        async with self._inhouse_ready_locks[(guild.id, reservation_id)]:
            result = await self._identity_call(self.queues.ready, guild.id, reservation_id, user_id, accept)
            if result["status"] == "started":
                await self._arencup_match_started(guild.id, result["match_id"])
                self._schedule_voice(guild, result["match_id"])
            reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation_id)
            channel = guild.get_channel(reservation["notice_channel_id"]) if reservation["notice_channel_id"] else None
            if channel and reservation["notice_message_id"]:
                try:
                    message = await channel.fetch_message(reservation["notice_message_id"])
                    if result["status"] == "ready":
                        count = sum(player["confirmed"] for player in reservation["players"])
                        embed = discord.Embed(title=_("Ready check #{id}").format(id=reservation_id), description=_("{count}/10 ready · deadline <t:{deadline}:R>").format(count=count, deadline=reservation["expires_at"]), colour=discord.Colour.gold())
                        await message.edit(embed=embed, view=ReadyView(self))
                    else:
                        await message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not update ready check %s", reservation_id)
            if result["status"] in ("cancelled", "started"):
                await self._refresh_inhouse_queue(guild, reservation["queue_id"])
                if result["status"] == "cancelled":
                    await self._inhouse_try_reserve(guild, reservation["queue_id"])
            return result

    async def inhouse_ready_interaction(self, interaction, accept):
        try:
            reservation_id = await self._identity_call(self.queues.reservation_by_notice, interaction.guild.id, interaction.message.id)
            if not reservation_id:
                raise QueueError("Ready check not found")
            result = await self._inhouse_apply_ready(interaction.guild, reservation_id, interaction.user.id, accept)
            if result["status"] == "started":
                try:
                    thread_id = await self._inhouse_open_lobby(interaction.guild, reservation_id)
                    await interaction.followup.send(_("Match ready: <#{thread}>.").format(thread=thread_id), ephemeral=True)
                except (QueueError, sqlite3.Error, discord.HTTPException):
                    log.exception("Match created but lobby setup failed")
                    await interaction.followup.send(_("Match created, but lobby setup failed. Use /inhouse lobby {id}.").format(id=reservation_id), ephemeral=True)
                return
            await interaction.followup.send(_("Ready check cancelled.") if result["status"] == "cancelled" else _("You are ready."), ephemeral=True)
        except (QueueError, sqlite3.Error, MatchError) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the queue."), ephemeral=True)

    async def _inhouse_open_lobby(self, guild, reservation_id):
        async with self._inhouse_lobby_locks[(guild.id, reservation_id)]:
            reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation_id)
            if reservation["status"] != "started":
                raise QueueError("Match has not started")
            thread = guild.get_thread(reservation["lobby_thread_id"]) if reservation["lobby_thread_id"] else None
            if reservation["lobby_thread_id"] and thread is None:
                try:
                    thread = await guild.fetch_channel(reservation["lobby_thread_id"])
                except discord.NotFound:
                    await self._identity_call(self.queues.clear_missing_lobby, guild.id, reservation_id, reservation["lobby_thread_id"])
            if thread is None:
                queue = await self._identity_call(self.queues.get_queue, guild.id, reservation["queue_id"])
                channel = guild.get_channel(queue["channel_id"])
                if channel is None:
                    raise QueueError("Queue channel not found")
                thread = await channel.create_thread(name=f"Inhouse #{reservation_id}", type=discord.ChannelType.private_thread, invitable=False, auto_archive_duration=1440)
                try:
                    await self._identity_call(self.queues.set_lobby, guild.id, reservation_id, thread.id)
                except Exception:
                    try:
                        await thread.edit(archived=True)
                    except discord.HTTPException:
                        log.warning("Could not archive unlinked inhouse lobby")
                    raise
            for player in reservation["players"]:
                member = guild.get_member(player["user_id"]) if player["user_id"] else None
                if member is None:
                    raise QueueError("A player is unavailable in this server")
                await thread.add_user(member)
            if reservation["lobby_message_id"] and reservation["lobby_thread_id"] == thread.id:
                try:
                    panel = await thread.fetch_message(reservation["lobby_message_id"])
                    embed, view = await self._inhouse_lobby_display(guild.id, reservation)
                    await panel.edit(embed=embed, view=view)
                    return thread.id
                except discord.NotFound:
                    await self._identity_call(self.queues.clear_missing_lobby_message, guild.id, reservation_id, reservation["lobby_message_id"])
            embed, view = await self._inhouse_lobby_display(guild.id, reservation)
            panel = await thread.send(embed=embed, view=view)
            try:
                await self._identity_call(self.queues.set_lobby_message, guild.id, reservation_id, thread.id, panel.id)
            except Exception:
                try:
                    await panel.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable unbound inhouse lobby panel")
                raise
            return thread.id

    async def _inhouse_lobby_display(self, guild_id, reservation):
        rating = await self._identity_call(self.ratings.game_ratings, guild_id, reservation["match_id"])
        if not rating:
            rating = (await self._identity_call(self.ratings.matchmaking_snapshot, guild_id, reservation["queue_id"], [p["user_id"] for p in reservation["players"] if p["user_id"]]))["ratings"]
        game = await self._identity_call(self.matches.get_match, guild_id, reservation["match_id"])
        lines = []
        for side in ("a", "b"):
            lines.append(f"{'🔵' if side == game['blue_side'] else '🔴'} **{side.upper()}**")
            lines.extend(f"{self.position_icon(p['lane'])} {p['lane'].upper()} · <@{p['user_id']}>" + (f" · {rating[p['user_id']]:.0f} MMR" if p["user_id"] in rating else "") for p in reservation["players"] if p["side"] == side)
        state = game["result_state"]
        descriptions = {
            "none": "Partida en curso. Al terminar, declara el equipo ganador.",
            "pending": f"Resultado propuesto: equipo {(game['proposed_winner'] or '?').upper()}. Debe confirmarlo el equipo contrario.",
            "disputed": "Resultado en disputa. El equipo de moderación debe resolverlo.",
            "confirmed": f"Resultado confirmado: gana el equipo {(game['winner'] or '?').upper()}.",
            "void": "Partida anulada.",
        }
        lines.extend(("", descriptions.get(state, "Estado de resultado no disponible.")))
        voice = await self._identity_call(self.voice.session, guild_id, reservation["match_id"])
        if voice:
            rooms = {room["side"]: room for room in voice["rooms"] if room["state"] == "active" and room["channel_id"]}
            if rooms:
                lines.append("\n🔊 " + " · ".join(f"Equipo {side.upper()}: <#{rooms[side]['channel_id']}>" for side in ('a', 'b') if side in rooms))
        embed = discord.Embed(title=_("Inhouse match #{id}").format(id=reservation["match_id"]), description="\n".join(lines), colour=discord.Colour.blurple())
        if reservation.get('lobby_info'):
            embed.add_field(name="📋 Información para la partida", value=reservation['lobby_info'].replace('@', '@\u200b'), inline=False)
        return embed, InhouseLobbyView(self, state)

    async def _inhouse_refresh_lobby(self, guild, reservation_id):
        try:
            async with self._inhouse_lobby_locks[(guild.id, reservation_id)]:
                reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation_id)
                if not reservation["lobby_thread_id"] or not reservation["lobby_message_id"]:
                    return False
                thread = guild.get_thread(reservation["lobby_thread_id"])
                if thread is None:
                    thread = await guild.fetch_channel(reservation["lobby_thread_id"])
                embed, view = await self._inhouse_lobby_display(guild.id, reservation)
                message = await thread.fetch_message(reservation["lobby_message_id"])
                await message.edit(embed=embed, view=view)
                return True
        except (discord.HTTPException, sqlite3.Error, QueueError, MatchError):
            log.warning("Could not refresh inhouse lobby %s", reservation_id)
            return False

    async def _inhouse_lobby_match(self, interaction):
        if interaction.guild is None or interaction.channel is None:
            raise QueueError("This only works in a server.")
        reservation = await self._identity_call(self.queues.reservation_by_thread, interaction.guild.id, interaction.channel.id)
        if not reservation or reservation["status"] != "started":
            raise QueueError("Use this in the private inhouse lobby")
        return reservation

    async def inhouse_result_interaction(self, interaction, winner):
        try:
            reservation = await self._inhouse_lobby_match(interaction)
            await self._identity_call(self.matches.report, interaction.guild.id, reservation["match_id"], interaction.user.id, winner, f"discord:{interaction.id}")
            await self._inhouse_refresh_lobby(interaction.guild, reservation["id"])
            await interaction.channel.send(_("Side {side} is proposed as winner. The opposing side must confirm or dispute.").format(side=winner.upper()))
            await interaction.followup.send(_("Result proposed; awaiting the opposing side."), ephemeral=True)
        except (QueueError, MatchError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the match."), ephemeral=True)

    async def inhouse_result_decision(self, interaction, accept):
        try:
            reservation = await self._inhouse_lobby_match(interaction)
            pending = await self._identity_call(self.matches.pending_result, interaction.guild.id, reservation["match_id"])
            if not pending or pending["state"] != "pending":
                raise MatchError("No result is awaiting confirmation")
            await self._identity_call(self.matches.respond, interaction.guild.id, reservation["match_id"], interaction.user.id, pending["report_id"], accept, f"discord:{interaction.id}")
            await self._inhouse_refresh_lobby(interaction.guild, reservation["id"])
            message = _("Result confirmed.") if accept else _("Result disputed; staff must resolve it.")
            if accept:
                await self._inhouse_announce_result(interaction.channel, reservation)
            else:
                await interaction.channel.send(message)
            await interaction.followup.send(message, ephemeral=True)
        except (QueueError, MatchError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the match."), ephemeral=True)
