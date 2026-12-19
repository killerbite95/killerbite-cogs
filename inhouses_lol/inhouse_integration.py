"""Discord adapter for inhouse queues; decisions remain in QueueStore."""

import asyncio
import logging
import sqlite3

import discord
from redbot.core.i18n import Translator

from .inhouse_ui import QueueView, PreferenceView, DuoSelectView, DuoInviteView, ReadyView, InhouseLobbyView, RankingView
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
        embed.set_footer(text=_("Scope {scope} · Page {page}").format(scope=scope_id, page=page + 1))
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
        thread = guild.get_thread(reservation["lobby_thread_id"]) if reservation and reservation["lobby_thread_id"] else None
        if thread is None and reservation and reservation["lobby_thread_id"]:
            try:
                thread = await guild.fetch_channel(reservation["lobby_thread_id"])
            except discord.HTTPException:
                log.warning("Could not find corrected result lobby %s", game_id)
        if thread:
            return await self._inhouse_announce_result(thread, reservation)
        else:
            failures = await self._inhouse_refresh_later_results(guild, game_id)
            failures.extend(await self._refresh_inhouse_boards(guild))
            if reservation and reservation["lobby_thread_id"]:
                failures.append(game_id)
            return failures

    async def _inhouse_queue_embed(self, guild_id, queue_id):
        queue = await self._identity_call(self.queues.get_queue, guild_id, queue_id)
        entries = queue["entries"]
        mmr = await self._identity_call(self.ratings.matchmaking_snapshot, guild_id, queue_id, [p["user_id"] for p in entries])
        status = _("Open") if queue["enabled"] else _("Closed")
        title = _("Inhouse · {name}").format(name=queue["name"])
        embed = discord.Embed(title=title, colour=discord.Colour.green() if queue["enabled"] else discord.Colour.dark_grey())
        embed.description = _("{status} · {count} waiting · ready check {seconds}s").format(status=status, count=len(entries), seconds=queue["ready_seconds"])
        if queue["test_mode"]:
            embed.description += "\n" + _("Test mode · excluded from profiles")
        lines = []
        for item in entries[:15]:
            prefs = [f"{self.position_icon(item['primary_lane'])} {item['primary_lane'].upper()}"] if item["primary_lane"] else []
            if item["secondary_lane"]:
                prefs.append(f"{self.position_icon(item['secondary_lane'])} {item['secondary_lane'].upper()}")
            if item["fill"]:
                prefs.append(f"{self.position_icon('fill')} " + _("Fill"))
            duo = " 👥" if item["duo_id"] else ""
            if item["duo_id"] and not any(p["user_id"] == item["duo_id"] for p in entries):
                duo = " ⏳ " + _("waiting for duo")
            line = f"<@{item['user_id']}> · {mmr['ratings'][item['user_id']]:.0f} MMR · {' / '.join(prefs)}{duo}"
            if sum(len(value) + 1 for value in lines) + len(line) > 940:
                break
            lines.append(line)
        if len(entries) > len(lines):
            lines.append(_("And {count} more players.").format(count=len(entries) - len(lines)))
        embed.add_field(name=_("Players"), value="\n".join(lines) or "—", inline=False)
        missing = []
        for lane in LANES:
            eligible = sum(item["primary_lane"] == lane or item["secondary_lane"] == lane or item["fill"] for item in entries)
            if eligible < 2:
                missing.append(f"{self.position_icon(lane)} {lane.upper()} {2 - eligible}")
        if len(entries) < 10:
            reason = _("Need {count} more players.").format(count=10 - len(entries))
        else:
            reason = _("Waiting for a compatible 5v5; positions or duos may conflict.")
        if missing:
            reason += "\n" + _("Still needed: {roles}").format(roles=", ".join(missing))
        embed.add_field(name=_("Queue status"), value=reason, inline=False)
        embed.set_footer(text=_("Queue #{id} · Scope {scope}").format(id=queue_id, scope=mmr["scope"]))
        return queue, embed

    async def _refresh_inhouse_queue(self, guild, queue_id):
        async with self._inhouse_locks[(guild.id, queue_id)]:
            queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
            channel = guild.get_channel(queue["channel_id"])
            if not channel or not queue["message_id"]:
                return False
            try:
                message = await channel.fetch_message(queue["message_id"])
                await message.edit(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"])))
                return True
            except discord.HTTPException:
                log.warning("Could not refresh inhouse queue %s", queue_id)
                return False

    async def inhouse_setup_confirm(self, interaction, channel_id, name, seconds, test_mode):
        if not (interaction.user.guild_permissions.manage_guild or await self.bot.is_admin(interaction.user)):
            await interaction.followup.send(_("Only admins can manage queues."), ephemeral=True)
            return
        channel = interaction.guild.get_channel(channel_id)
        if channel is None:
            await interaction.followup.send(_("Queue channel not found."), ephemeral=True)
            return
        try:
            queue_id = await self._inhouse_create_queue(interaction.guild, channel, name, seconds, test_mode, interaction.user.id)
            await interaction.followup.send(_("Queue #{id} created.").format(id=queue_id), ephemeral=True)
        except (QueueError, sqlite3.Error, discord.HTTPException):
            log.exception("Could not create inhouse queue")
            await interaction.followup.send(_("Could not create the queue. Check permissions."), ephemeral=True)

    async def _inhouse_create_queue(self, guild, channel, name, seconds, test_mode, actor_id):
        queue_id, message = None, None
        try:
            queue_id = await self._identity_call(self.queues.create_queue, guild.id, name, channel.id, seconds, test_mode, actor_id)
            queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
            message = await channel.send(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"])))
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

    async def _inhouse_configure_queue(self, guild, queue_id, enabled, ready_seconds, cancel_pending, actor_id):
        cancelled = await self._identity_call(self.queues.configure, guild.id, queue_id, enabled, ready_seconds, cancel_pending, actor_id)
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
        if not await self._refresh_inhouse_queue(guild, queue_id):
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
        message = None
        try:
            queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
            channel = guild.get_channel(queue["channel_id"])
            if channel is None:
                raise QueueError("Queue channel not found")
            message = await channel.send(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"])))
            await self._identity_call(self.queues.set_message, guild.id, queue_id, message.id)
            return message.id
        except (QueueError, sqlite3.Error, discord.HTTPException):
            if message:
                try:
                    await message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable unbound queue message")
            raise

    async def _inhouse_move_queue(self, guild, queue_id, target, actor_id):
        queue, embed = await self._inhouse_queue_embed(guild.id, queue_id)
        message = await target.send(embed=embed, view=QueueView(self, enabled=bool(queue["enabled"])))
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
        await interaction.followup.send(_("Choose your positions, then join."), view=PreferenceView(self, queue_id, interaction.user.id), ephemeral=True)

    async def inhouse_join_interaction(self, interaction, queue_id, primary, secondary, fill):
        try:
            await self._identity_call(self.queues.join, interaction.guild.id, queue_id, interaction.user.id, primary, secondary, fill)
            await self._refresh_inhouse_queue(interaction.guild, queue_id)
            await self._inhouse_try_reserve(interaction.guild, queue_id)
            await interaction.followup.send(_("Queue preferences saved."), ephemeral=True)
        except (QueueError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."), ephemeral=True)

    async def inhouse_leave_interaction(self, interaction):
        try:
            queue_id = await self._identity_call(self.queues.queue_by_message, interaction.guild.id, interaction.message.id)
            if not queue_id:
                raise QueueError("Queue not found")
            await self._identity_call(self.queues.leave, interaction.guild.id, queue_id, interaction.user.id)
            await self._refresh_inhouse_queue(interaction.guild, queue_id)
            await interaction.followup.send(_("You left the queue."), ephemeral=True)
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

    async def inhouse_invite_interaction(self, interaction, queue_id, player):
        try:
            invite_id = await self._identity_call(self.queues.invite, interaction.guild.id, queue_id, interaction.user.id, player.id)
            queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
            channel = interaction.guild.get_channel(queue["channel_id"])
            if channel is None:
                raise QueueError("Queue channel not found")
            message = await channel.send(_("{player}, {inviter} invited you to duo.").format(player=player.mention, inviter=interaction.user.mention), view=DuoInviteView(self))
            await self._identity_call(self.queues.set_invite_notice, interaction.guild.id, invite_id, message.id)
            await interaction.followup.send(_("Duo invitation sent."), ephemeral=True)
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
        if not queue["enabled"]:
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
                    await thread.fetch_message(reservation["lobby_message_id"])
                    return thread.id
                except discord.NotFound:
                    await self._identity_call(self.queues.clear_missing_lobby_message, guild.id, reservation_id, reservation["lobby_message_id"])
            lines = []
            rating = await self._identity_call(self.ratings.game_ratings, guild.id, reservation["match_id"])
            if not rating:
                rating = (await self._identity_call(self.ratings.matchmaking_snapshot, guild.id, reservation["queue_id"], [p["user_id"] for p in reservation["players"] if p["user_id"]]))["ratings"]
            game = await self._identity_call(self.matches.get_match, guild.id, reservation["match_id"])
            for side in ("a", "b"):
                lines.append(f"{'🔵' if side == game['blue_side'] else '🔴'} **{side.upper()}**")
                lines.extend(f"{self.position_icon(p['lane'])} {p['lane'].upper()} · <@{p['user_id']}>" + (f" · {rating[p['user_id']]:.0f} MMR" if p["user_id"] in rating else "") for p in reservation["players"] if p["side"] == side)
            embed = discord.Embed(title=_("Inhouse match #{id}").format(id=reservation["match_id"]), description="\n".join(lines), colour=discord.Colour.blurple())
            panel = await thread.send(embed=embed, view=InhouseLobbyView(self))
            try:
                await self._identity_call(self.queues.set_lobby_message, guild.id, reservation_id, thread.id, panel.id)
            except Exception:
                try:
                    await panel.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable unbound inhouse lobby panel")
                raise
            return thread.id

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
            message = _("Result confirmed.") if accept else _("Result disputed; staff must resolve it.")
            if accept:
                await self._inhouse_announce_result(interaction.channel, reservation)
            else:
                await interaction.channel.send(message)
            await interaction.followup.send(message, ephemeral=True)
        except (QueueError, MatchError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the match."), ephemeral=True)
