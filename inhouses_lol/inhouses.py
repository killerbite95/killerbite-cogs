"""Independent Inhouse queues and competitive matches."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import tempfile
import weakref
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path
from redbot.core.i18n import Translator, cog_i18n

from .identity_service import IdentityService
from .identity_store import IdentityStore
from .identity_panel import IdentityPanel, profile_embed
from .inhouse_integration import InhouseIntegration
from .inhouse_ui import SetupView, QueueView, DuoInviteView, ReadyView, InhouseLobbyView, RankingView
from .match_store import MatchStore, MatchError
from .moderation_store import ModerationStore
from .queue_store import QueueStore, QueueError
from .rating_math import RatingRules, rate_match
from .rating_store import RatingStore
from .position_icons import PositionIcons
from .match_schema import MatchSchema
from .season_store import SeasonStore, SeasonError
from .voice_store import VoiceStore, VoiceError
from .voice_integration import VoiceIntegration
from .arencup_store import ArenCupStore
from .nan_store import NanStore
from .nan_global import NanGlobalLedger
from .migration import migrate, imported_ledger_key, MigrationError

_ = Translator("Inhouses", __file__)
log = logging.getLogger("red.killerbite-cogs.inhouses_lol")
COLOR_TEAM = discord.Color.from_rgb(0xC8, 0xAA, 0x6E)
PRIVATE_DELETE_AFTER = 20.0


def _known_kda(rows):
    values = [row["player_stats"] for row in rows if row.get("status") != "void" and isinstance(row.get("player_stats"), dict) and all(isinstance(row["player_stats"].get(k), int) and not isinstance(row["player_stats"][k], bool) and row["player_stats"][k] >= 0 for k in ("kills", "deaths", "assists"))]
    return (len(values), *(sum(item[key] for item in values) for key in ("kills", "deaths", "assists")))


def _dashboard_page(*args, **kwargs):
    def decorate(function):
        function.__dashboard_decorator_params__ = (args, kwargs)
        return function
    return decorate


def _snapshot(source, destination):
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True)) as old:
        with closing(sqlite3.connect(destination)) as new:
            old.backup(new)


def _snapshot_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class PersonalRankingView(discord.ui.View):
    def __init__(self, cog, guild_id, user_id, has_next=False, scope=0):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        self.scope = scope
        self.page = 0
        self.lock = asyncio.Lock()
        self.previous.disabled = True
        self.next.disabled = not has_next

    async def interaction_check(self, interaction):
        if interaction.guild and interaction.guild.id == self.guild_id and interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("Esta clasificación pertenece a otro jugador.", ephemeral=True)
        return False

    async def change_page(self, interaction, delta):
        await interaction.response.defer()
        async with self.lock:
            page = max(0, self.page + delta)
            try:
                rows = await self.cog._identity_call(self.cog.ratings.leaderboard, self.guild_id, self.scope, 10, page * 10)
                if page and not rows:
                    await interaction.followup.send(content="No hay más páginas.", ephemeral=True)
                    return
                embed = await self.cog._inhouse_ranking_embed(self.guild_id, self.scope, page)
                following = await self.cog._identity_call(self.cog.ratings.leaderboard, self.guild_id, self.scope, 1, (page + 1) * 10)
                self.page = page
                self.previous.disabled = page == 0
                self.next.disabled = not bool(following)
                await interaction.edit_original_response(embed=embed, view=self)
            except (sqlite3.Error, discord.HTTPException):
                await interaction.followup.send(content="No se pudo actualizar la clasificación.", ephemeral=True)

    @discord.ui.button(label="Anterior", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        await self.change_page(interaction, -1)

    @discord.ui.button(label="Siguiente", style=discord.ButtonStyle.secondary)
    async def next(self, interaction, button):
        await self.change_page(interaction, 1)


class InhouseCenterView(discord.ui.View):
    def __init__(self, cog, user_id):
        super().__init__(timeout=180)
        self.cog, self.user_id = cog, user_id

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id and interaction.guild is not None:
            return True
        await interaction.response.send_message("Este panel pertenece a otro jugador.", ephemeral=True)
        return False

    @discord.ui.button(label="Mi perfil", style=discord.ButtonStyle.primary)
    async def profile(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            embed = await self.cog._inhouse_profile_embed(interaction.guild.id, interaction.user)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except (sqlite3.Error, ValueError):
            await interaction.followup.send(content="No se pudo abrir tu perfil.", ephemeral=True)

    @discord.ui.button(label="Clasificación", style=discord.ButtonStyle.secondary)
    async def ranking(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            embed = await self.cog._inhouse_ranking_embed(interaction.guild.id, 0, 0)
            following = await self.cog._identity_call(self.cog.ratings.leaderboard, interaction.guild.id, 0, 1, 10)
            view = PersonalRankingView(self.cog, interaction.guild.id, interaction.user.id, bool(following))
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except (sqlite3.Error, ValueError):
            await interaction.followup.send(content="No se pudo abrir la clasificación.", ephemeral=True)

    @discord.ui.button(label="Mis partidas", style=discord.ButtonStyle.secondary)
    async def active(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            rows = await self.cog._identity_call(self.cog.queues.player_reservations, interaction.guild.id, interaction.user.id)
            lines = [f"Partida #{row['match_id']} · <#{row['lobby_thread_id']}>" if row['lobby_thread_id'] else f"Confirmación #{row['id']} · pendiente" for row in rows[:20]]
            await interaction.followup.send(content="\n".join(lines) or "No tienes partidas o confirmaciones activas.", ephemeral=True)
        except sqlite3.Error:
            await interaction.followup.send(content="No se pudieron consultar tus partidas.", ephemeral=True)

    @discord.ui.button(label="Temporada", style=discord.ButtonStyle.secondary)
    async def season(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            seasons = await self.cog._identity_call(self.cog.seasons.list, interaction.guild.id)
            if not seasons:
                await interaction.followup.send(content="Todavía no hay temporadas.", ephemeral=True)
                return
            embed = await self.cog._inhouse_season_embed(interaction.guild.id, seasons[0], 0, 1)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except (SeasonError, sqlite3.Error):
            await interaction.followup.send(content="No se pudo consultar la temporada.", ephemeral=True)

    @discord.ui.button(label="Identidad Riot", style=discord.ButtonStyle.secondary)
    async def identity(self, interaction, button):
        if interaction.user.id != self.user_id or interaction.guild is None:
            await interaction.response.send_message("Este panel pertenece a otro jugador.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            profile = await self.cog._identity_call(self.cog.identity.list_profile, interaction.guild.id, interaction.user.id)
            view = IdentityPanel(self.cog.identity, interaction.guild.id, interaction.user.id, profile,
                                 views=self.cog._identity_views, is_active=lambda: self.cog._identity_active,
                                 call=self.cog._identity_call)
            await interaction.followup.send(embed=profile_embed(profile), view=view, ephemeral=True)
        except (ValueError, sqlite3.Error):
            await interaction.followup.send("No se pudo abrir la identidad. Inténtalo de nuevo.", ephemeral=True)


class CloseSeasonView(discord.ui.View):
    def __init__(self, cog, guild_id, season_id, user_id):
        super().__init__(timeout=60)
        self.cog, self.guild_id, self.season_id, self.user_id = cog, guild_id, season_id, user_id

    @discord.ui.button(label="Cerrar temporada", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las temporadas.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.stop()
        try:
            await self.cog._identity_call(self.cog.seasons.close, self.guild_id, interaction.user.id, None, self.season_id)
            await interaction.followup.send(content="Temporada cerrada. El MMR acumulado se conserva.", ephemeral=True)
        except (SeasonError, sqlite3.Error) as exc:
            message = _(str(exc)) if isinstance(exc, SeasonError) else "No se pudo cerrar la temporada."
            await interaction.followup.send(content=message, ephemeral=True)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction, button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content="La temporada sigue activa.", view=None)


class QueueAdminSelect(discord.ui.Select):
    def __init__(self, queues):
        options = [discord.SelectOption(label=f"#{q['id']} · {q['name']}"[:100], value=str(q['id'])) for q in queues]
        super().__init__(placeholder="Administrar una cola", options=options, row=0)

    async def callback(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.view.cog._inhouse_send_manage_panel(interaction, int(self.values[0]))
        except QueueError:
            await interaction.followup.send(content="Esta cola ya no existe o ha sido eliminada. Actualiza el panel para continuar.", ephemeral=True)
        except (sqlite3.Error, discord.HTTPException):
            await interaction.followup.send(content="No se pudo abrir la cola. Inténtalo de nuevo.", ephemeral=True)


class QueueAdminHomeView(discord.ui.View):
    def __init__(self, cog, guild_id, user_id, page, queues, has_next):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.user_id, self.page = cog, guild_id, user_id, page
        self.previous.disabled = page == 0
        self.next.disabled = not has_next
        if queues:
            self.add_item(QueueAdminSelect(queues))

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este panel pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    async def show_page(self, interaction, page):
        await interaction.response.defer()
        try:
            embed, view = await self.cog._inhouse_admin_home_page(self.guild_id, self.user_id, page)
            await interaction.message.edit(embed=embed, view=view)
            self.stop()
        except (sqlite3.Error, discord.HTTPException):
            await interaction.followup.send(content="No se pudo actualizar el panel de administración.", ephemeral=True)

    @discord.ui.button(label="Anterior", style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, interaction, button):
        await self.show_page(interaction, max(0, self.page - 1))

    @discord.ui.button(label="Siguiente", style=discord.ButtonStyle.secondary, row=1)
    async def next(self, interaction, button):
        await self.show_page(interaction, self.page + 1)

    @discord.ui.button(label="Actualizar", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction, button):
        await self.show_page(interaction, self.page)

    @discord.ui.button(label="Crear cola", style=discord.ButtonStyle.primary, row=1)
    async def create(self, interaction, button):
        view = SetupView(self.cog, self.guild_id, interaction.channel.id, self.user_id)
        await interaction.response.send_message("Crea una cola en este canal. La cola permanece abierta hasta que se cierre o lo indique el horario.", view=view, ephemeral=True)


class DeleteQueueView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id):
        super().__init__(timeout=60)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.used = False

    @discord.ui.button(label="Confirmar eliminación", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        if self.used:
            await interaction.response.send_message("Esta confirmación ya se ha utilizado.", ephemeral=True)
            return
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.stop()
        try:
            failures = await self.cog._inhouse_delete_queue(interaction.guild, self.queue_id, interaction.user.id)
            message = f"La cola #{self.queue_id} se ha eliminado lógicamente. El historial y el MMR se han conservado."
            if 'panel' in failures:
                message += " Discord no permitió borrar el panel; se intentó desactivarlo visualmente."
            if any(failure != 'panel' for failure in failures):
                message += " No se pudieron actualizar algunos avisos de Discord."
            await interaction.followup.send(content=message, ephemeral=True)
        except QueueError as exc:
            await interaction.followup.send(content=_(str(exc)), ephemeral=True)
        except sqlite3.Error:
            log.exception("Could not delete inhouse queue %s", self.queue_id)
            await interaction.followup.send(content="No se pudo eliminar la cola. Inténtalo de nuevo.", ephemeral=True)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction, button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Eliminación cancelada.", view=None)


@cog_i18n(_)
class Inhouses(VoiceIntegration, InhouseIntegration, commands.Cog):
    """Colas, partidas internas, MMR y clasificaciones de League of Legends."""
    __author__ = "Killerbite95"
    __version__ = "0.1.0"

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x6C691032, force_registration=True)
        self.config.register_guild(enabled=True)
        path = cog_data_path(self) / "inhouses_lol.sqlite3"
        self.identity = IdentityStore(path)
        self.schema = MatchSchema(path)
        self.moderation = ModerationStore(path, QueueStore._cancel_reservation)
        self.ratings = RatingStore(path, RatingRules, rate_match)
        self.matches = MatchStore(path, self.ratings)
        self.seasons = SeasonStore(path)
        self.voice = VoiceStore(path)
        self.queues = QueueStore(path, MatchStore.create_inhouse_in_transaction, self.ratings, self.moderation, self.seasons, self.voice)
        self.arencup_store = ArenCupStore(path)
        self.nan_store = NanStore(path)
        self.nan_global = NanGlobalLedger(cog_data_path(raw_name="InhousesGlobal") / "nan_global.sqlite3")
        self._identity_call = IdentityService().call
        self._locks = defaultdict(asyncio.Lock)
        self._inhouse_locks = defaultdict(asyncio.Lock)
        self._inhouse_lobby_locks = defaultdict(asyncio.Lock)
        self._inhouse_ready_locks = defaultdict(asyncio.Lock)
        self._inhouse_board_locks = defaultdict(asyncio.Lock)
        self._inhouse_result_locks = defaultdict(asyncio.Lock)
        self._voice_locks = defaultdict(asyncio.Lock)
        self._voice_tasks = {}
        self._schedule_states = {}
        self.position_icons = PositionIcons()
        self._views = []
        self._identity_views = weakref.WeakSet()
        self._identity_active = False
        self._recovery_task = None
        self._icon_task = None

    async def cog_load(self):
        for store in (self.identity, self.schema, self.queues, self.ratings, self.moderation, self.seasons, self.voice, self.arencup_store, self.nan_store, self.nan_global):
            await self._identity_call(store.initialize)
        source = cog_data_path(raw_name="ScrimsLoL") / "identities.sqlite3"
        existing_key = await self._identity_call(imported_ledger_key, self.identity.path)
        if existing_key and not await self._identity_call(self.nan_global.has_import, existing_key):
            raise MigrationError("La migración existe, pero falta la contabilidad global de NaN; restaura ambas copias.")
        if not existing_key and source.exists():
            with tempfile.TemporaryDirectory(prefix="inhouses-migration-") as temp:
                snapshot = Path(temp) / "source.sqlite3"
                await self._identity_call(_snapshot, source, snapshot)
                digest = await self._identity_call(_snapshot_digest, snapshot)
                source_key = "legacy_" + digest
                await self._identity_call(self.nan_global.import_legacy, snapshot, source_key)
                await self._identity_call(migrate, snapshot, self.identity.path, None, source_key)
        try:
            self._views = [QueueView(self), DuoInviteView(self), ReadyView(self), InhouseLobbyView(self), RankingView(self)]
            for view in self._views:
                self.bot.add_view(view)
            self._recovery_task = asyncio.create_task(self._recovery_loop())
            self._icon_task = asyncio.create_task(self._load_position_icons())
            self._identity_active = True
        except BaseException:
            self.cog_unload()
            raise

    def cog_unload(self):
        self._identity_active = False
        for task in (self._recovery_task, self._icon_task):
            if task:
                task.cancel()
        for task in list(self._voice_tasks.values()):
            task.cancel()
        for view in self._views:
            view.stop()
        self._views.clear()
        for view in list(self._identity_views):
            view.stop()
        self._identity_views.clear()

    async def red_delete_data_for_user(self, *, requester, user_id):
        await self._voice_revoke_user(user_id)
        # Operations use independent short-lived connections and preserve the
        # existing anonymous competitive history as defined by each store.
        for store in (self.nan_store, self.arencup_store, self.queues, self.ratings,
                      self.moderation, self.schema, self.identity):
            await self._identity_call(store.delete_user, user_id)

    async def _load_position_icons(self):
        await self.bot.wait_until_ready()
        while True:
            previous = {lane: str(self.position_icon(lane)) for lane in ("top", "jungle", "mid", "adc", "support", "fill")}
            await self.position_icons.refresh(self.bot)
            current = {lane: str(self.position_icon(lane)) for lane in previous}
            if current != previous:
                for guild in self.bot.guilds:
                    try:
                        for queue in await self._identity_call(self.queues.list_queues, guild.id):
                            await self._refresh_inhouse_queue(guild, queue["id"])
                    except (QueueError, sqlite3.Error, discord.HTTPException):
                        log.warning("Could not refresh queue icons in guild %s", guild.id)
            await asyncio.sleep(600)

    def position_icon(self, lane):
        return self.position_icons.get(lane)

    async def _arencup_match_started(self, guild_id, game_id):
        # Draft and recognition workers remain disabled during this milestone.
        return None

    async def _recovery_loop(self):
        await self.bot.wait_until_ready()
        for guild in self.bot.guilds:
            try:
                for queue in await self._identity_call(self.queues.list_queues, guild.id):
                    await self._refresh_inhouse_queue(guild, queue["id"])
            except (QueueError, sqlite3.Error, discord.HTTPException):
                log.warning("Could not restore inhouse queue panels in guild %s", guild.id)
        while True:
            try:
                expired = await self._identity_call(self.queues.expire)
                for item in expired:
                    guild = self.bot.get_guild(item["guild_id"])
                    if guild:
                        channel = guild.get_channel(item["notice_channel_id"]) if item["notice_channel_id"] else None
                        if channel and item["notice_message_id"]:
                            try:
                                message = await channel.fetch_message(item["notice_message_id"])
                                await message.edit(view=None)
                            except discord.HTTPException:
                                log.warning("Could not disable expired ready check")
                        await self._refresh_inhouse_queue(guild, item["queue_id"])
                for item in await self._identity_call(self.queues.queues_ready_to_match):
                    guild = self.bot.get_guild(item["guild_id"])
                    if guild:
                        await self._inhouse_try_reserve(guild, item["id"])
                for item in await self._identity_call(self.queues.pending):
                    guild = self.bot.get_guild(item["guild_id"])
                    if not guild:
                        continue
                    channel = guild.get_channel(item["notice_channel_id"]) if item["notice_channel_id"] else None
                    if channel and item["notice_message_id"]:
                        try:
                            await channel.fetch_message(item["notice_message_id"])
                        except discord.NotFound:
                            await self._identity_call(self.queues.clear_missing_notice, guild.id, item["id"], item["notice_message_id"])
                            item["notice_message_id"] = None
                    if not item["notice_message_id"]:
                        await self._inhouse_publish_ready(guild, item["id"])
                for guild in self.bot.guilds:
                    await self._inhouse_recover_dirty_results(guild)
                    for item in await self._identity_call(self.voice.work_items, guild.id):
                        self._schedule_voice(guild, item["game_id"])
                    states = await self._identity_call(self.queues.scheduled_states, guild.id)
                    previous = self._schedule_states.get(guild.id, {})
                    for queue_id, is_open in states.items():
                        if queue_id in previous and previous[queue_id] != is_open:
                            await self._refresh_inhouse_queue(guild, queue_id)
                    self._schedule_states[guild.id] = states
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Inhouse recovery failed (%s)", type(exc).__name__)
            await asyncio.sleep(60)

    async def _reply(self, ctx, content=None, *, embed=None, view=None, keep=False):
        if ctx.interaction is not None:
            kwargs = {"ephemeral": True}
            if content is not None:
                kwargs["content"] = content
            if embed is not None:
                kwargs["embed"] = embed
            types = tuple(cls for cls in (getattr(discord.ui, "View", None), getattr(discord.ui, "LayoutView", None)) if isinstance(cls, type))
            if types and isinstance(view, types):
                kwargs["view"] = view
            if ctx.interaction.response.is_done():
                return await ctx.interaction.followup.send(**kwargs)
            return await ctx.send(**kwargs)
        return await ctx.send(content, embed=embed, view=view, delete_after=None if keep else PRIVATE_DELETE_AFTER)

    async def _require_guild(self, ctx):
        if ctx.guild is None:
            await self._reply(ctx, _("This command only works in a server."))
        return ctx.guild

    async def _inhouse_admin_home_page(self, guild_id, user_id, page=0):
        queues = await self._identity_call(self.queues.list_queues, guild_id)
        page = min(max(0, page), max(0, (len(queues) - 1) // 5))
        selected = queues[page * 5:(page + 1) * 5]
        lines = []
        for item in selected:
            q = await self._identity_call(self.queues.get_queue, guild_id, item['id'])
            settings = await self._identity_call(self.ratings.current_settings, guild_id, 0, q['id'])
            state = 'CERRADA' if not q['enabled'] else 'SUSPENDIDA' if q['suspended'] else 'ABIERTA' if q['schedule_open'] else 'PROGRAMADA'
            yes = lambda value: 'Activado' if value else 'Desactivado'
            lines.append(f"**#{q['id']} · {discord.utils.escape_markdown(q['name'])}**\nCanal: <#{q['channel_id']}> · Estado: {state} · Jugadores: {len(q['entries'])}/10\nMMR: {'Independiente' if settings['independent'] else 'Global'} · Tiempo para confirmar una partida: {q['ready_seconds']} segundos\nHorario: {'Configurado' if q['schedule'] else 'Siempre disponible'} · Dúos: {yes(q['allow_duo'])} · Fill: {yes(q['allow_fill'])} · Secundaria: {yes(q['allow_secondary'])}")
        embed = discord.Embed(title="⚙️ Administración de colas de Inhouses", description="\n\n".join(lines) or "No hay colas. Crea una para comenzar.", colour=COLOR_TEAM)
        embed.set_footer(text=f"Página {page + 1} · Selecciona una cola para administrarla")
        return embed, QueueAdminHomeView(self, guild_id, user_id, page, selected, (page + 1) * 5 < len(queues))

    def _dashboard_register(self, dashboard=None):
        dashboard = dashboard or self.bot.get_cog("Dashboard")
        if dashboard is None:
            return
        try:
            handler = dashboard.rpc.third_parties_handler
            previous = getattr(self, "_dashboard_handlers", ())
            if any(item is handler for item in previous):
                return
            handler.add_third_party(self)
            self._dashboard_handlers = (*previous, handler)
        except Exception as exc:
            log.error("Dashboard registration failed (%s)", type(exc).__name__)

    @commands.Cog.listener()
    async def on_dashboard_cog_add(self, dashboard):
        self._dashboard_register(dashboard)

    @_dashboard_page(name=None, description="Resumen de Inhouses", methods=("GET",), context_ids=["guild_id", "user_id"])
    async def dashboard_home(self, guild_id, **kwargs):
        guild = self.bot.get_guild(guild_id)
        user = kwargs.get("user")
        member = guild.get_member(getattr(user, "id", 0)) if guild else None
        if not guild or not member or not (member.guild_permissions.manage_guild or await self.bot.is_mod(member) or getattr(user, "id", 0) in self.bot.owner_ids):
            return {"status": 1, "error_code": 403, "error_message": "No tienes permisos para acceder."}
        queues = await self._identity_call(self.queues.list_queues, guild.id)
        active = await self._identity_call(self.matches.active_count, guild.id)
        source = '<div><h3>Inhouses</h3><p>Colas abiertas: {{ open_queues|e }} · Partidas activas: {{ active|e }}</p><p>El MMR y las clasificaciones están disponibles en Discord.</p></div>'
        return {"status": 0, "web_content": {"source": source, "open_queues": sum(bool(q["enabled"] and q["schedule_open"]) for q in queues), "active": active}}

    @commands.hybrid_group(name="inhouse", autohelp=False)
    async def inhouse(self, ctx: commands.Context) -> None:
        """Consulta y juega partidas Inhouse de League of Legends."""
        if ctx.invoked_subcommand is None:
            guild = await self._require_guild(ctx)
            if guild is None:
                return
            queues = [q for q in await self._identity_call(self.queues.list_queues, guild.id) if q["enabled"] and q["schedule_open"]]
            links = []
            for item in queues[:10]:
                name = discord.utils.escape_markdown(item["name"])
                if item["message_id"]:
                    link = f"https://discord.com/channels/{guild.id}/{item['channel_id']}/{item['message_id']}"
                    links.append(f"[{name}]({link})")
                else:
                    links.append(name)
            embed = discord.Embed(title="Inhouses", description="Elige una cola para apuntarte.\n" + ("\n".join(links) or "No hay colas disponibles."), colour=COLOR_TEAM)
            embed.add_field(name="🎮 Cómo jugar", value="Elige tu posición en la cola y confirma cuando estén los diez jugadores. Al terminar, declara el ganador en el lobby.", inline=False)
            embed.add_field(name="🏆 Tu progreso", value="Consulta tu perfil, la clasificación, la temporada y tus partidas con los botones.", inline=False)
            await self._reply(ctx, embed=embed, view=InhouseCenterView(self, ctx.author.id))

    @commands.group(name="inhouseset")
    async def inhouseset(self, ctx: commands.Context) -> None:
        """Administra la configuración y moderación de Inhouses."""
        pass

    @inhouseset.command(name="setup")
    async def inhouse_setup(self, ctx: commands.Context, name: str, channel: Optional[discord.TextChannel] = None) -> None:
        """Crea una cola en el canal seleccionado."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        target = channel or ctx.channel
        try:
            queue_id = await self._inhouse_create_queue(guild, target, name, 120, False, ctx.author.id)
            await self._reply(ctx, _("Queue #{id} created.").format(id=queue_id))
        except (QueueError, sqlite3.Error, discord.HTTPException):
            log.exception("Could not create inhouse queue")
            await self._reply(ctx, _("Could not create the queue. Check permissions."))

    @inhouseset.command(name="wizard")
    async def inhouse_wizard(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Abre el asistente de creación de una cola."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        target = channel or ctx.channel
        description = ("Configura el nombre y el tiempo para confirmar una partida. Cuando se forme una partida, "
                       "los jugadores tendrán ese tiempo para aceptar. La cola permanece abierta hasta que se cierre o lo indique el horario. "
                       "Podrás revisar los valores antes de crearla y ajustar las demás opciones después.")
        embed = discord.Embed(title="⚙️ Crear cola de Inhouses", description=description, colour=COLOR_TEAM)
        embed.add_field(name="Canal de la cola", value=target.mention, inline=False)
        await self._reply(ctx, embed=embed, view=SetupView(self, guild.id, target.id, ctx.author.id), keep=True)

    @inhouseset.command(name="delete")
    async def inhouse_delete(self, ctx: commands.Context, queue_id: int) -> None:
        """Elimina una cola tras solicitar confirmación."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            queue = await self._identity_call(self.queues.get_queue, guild.id, queue_id)
        except QueueError:
            await self._reply(ctx, _("Queue not found."))
            return
        name = discord.utils.escape_markdown(queue["name"])
        await self._reply(ctx, f"¿Eliminar la cola #{queue_id} · {name}? Se ocultará y se cancelarán las esperas y confirmaciones pendientes. Se conservarán resultados, historial, MMR y auditoría. Esta cola no podrá volver a utilizarse.", view=DeleteQueueView(self, guild.id, queue_id, ctx.author.id), keep=True)

    async def inhouse_delete_prompt_interaction(self, interaction, queue_id):
        try:
            queue = await self._identity_call(self.queues.get_queue, interaction.guild.id, queue_id)
            name = discord.utils.escape_markdown(queue['name'])
            view = DeleteQueueView(self, interaction.guild.id, queue_id, interaction.user.id)
            await interaction.response.send_message(f"¿Eliminar la cola #{queue_id} · {name}? Se ocultará y se cancelarán las esperas y confirmaciones pendientes. Se conservarán resultados, historial, MMR y auditoría. Esta cola no podrá volver a utilizarse.", view=view, ephemeral=True)
        except QueueError:
            await interaction.response.send_message("Esta cola ya no existe o ha sido eliminada. Actualiza el panel para continuar.", ephemeral=True)
        except sqlite3.Error:
            await interaction.response.send_message("No se pudo consultar la cola.", ephemeral=True)

    @inhouseset.command(name="list")
    async def inhouse_admin_list(self, ctx: commands.Context) -> None:
        """Muestra todas las colas y su estado."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        queues = await self._identity_call(self.queues.list_queues, guild.id)
        lines = []
        for q in queues:
            settings = await self._identity_call(self.ratings.current_settings, guild.id, 0, q['id'])
            state = 'Cerrada' if not q['enabled'] else 'Suspendida' if q['suspended'] else 'Abierta' if q['schedule_open'] else 'Programada · fuera de horario'
            scope = 'Independiente' if settings['independent'] else 'Global'
            lines.append(f"**#{q['id']} · {discord.utils.escape_markdown(q['name'])}**\nCanal: <#{q['channel_id']}> · Estado: {state}\nJugadores: {q['waiting_count']}/10 · MMR: {scope}\nTiempo para confirmar una partida: {q['ready_seconds']} segundos")
        for offset in range(0, max(1, len(lines)), 10):
            await self._reply(ctx, embed=discord.Embed(title="Colas de Inhouses", description="\n\n".join(lines[offset:offset + 10]) or "No hay colas.", colour=COLOR_TEAM), keep=True)

    @inhouseset.command(name="season_start")
    async def inhouse_season_start(self, ctx: commands.Context, *, name: str) -> None:
        """Inicia una temporada conservando el MMR existente."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            season_id = await self._identity_call(self.seasons.start, guild.id, name, ctx.author.id)
            await self._reply(ctx, f"Temporada #{season_id} iniciada. El MMR acumulado se mantiene; solo cuentan partidas iniciadas desde ahora.")
        except (SeasonError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, SeasonError) else "No se pudo iniciar la temporada.")

    @inhouseset.command(name="voice")
    async def inhouse_voice(self, ctx: commands.Context, category: discord.CategoryChannel, waiting: Optional[discord.VoiceChannel] = None) -> None:
        """Activa salas privadas por equipo y configura una sala de espera opcional."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        if category.guild.id != guild.id or (waiting and waiting.guild.id != guild.id):
            await self._reply(ctx, "Elige canales de este servidor.")
            return
        if not getattr(getattr(self.bot, "intents", None), "voice_states", False):
            await self._reply(ctx, "La integración necesita el intent de estados de voz del bot.")
            return
        try:
            await self._identity_call(self.voice.configure, guild.id, True, category.id, waiting.id if waiting else None, ctx.author.id)
            await self._reply(ctx, "Voz configurada para partidas futuras. Solo se moverá automáticamente a quienes estén en la sala de espera indicada.")
        except (VoiceError, sqlite3.Error):
            await self._reply(ctx, "No se pudo guardar la configuración de voz.")

    @inhouseset.command(name="voiceoff")
    async def inhouse_voice_off(self, ctx: commands.Context) -> None:
        """Desactiva la creación de salas para partidas futuras."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            config = await self._identity_call(self.voice.config, guild.id)
            await self._identity_call(self.voice.configure, guild.id, False, config['category_id'] if config else None, config['waiting_id'] if config else None, ctx.author.id)
            await self._reply(ctx, "La creación de salas de voz está desactivada. Las salas existentes se gestionarán al finalizar sus partidas.")
        except (VoiceError, sqlite3.Error):
            await self._reply(ctx, "No se pudo guardar la configuración de voz.")

    @inhouseset.command(name="voicestatus")
    async def inhouse_voice_status(self, ctx: commands.Context) -> None:
        """Consulta las creaciones de voz que requieren revisión."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        issues = await self._identity_call(self.voice.issues, guild.id)
        lines = [f"Partida #{item['game_id']} · equipo {item['side'].upper()} · `{item['name']}`" for item in issues[:20]]
        text = "No hay creaciones de voz pendientes de revisión." if not lines else "Discord no confirmó estas creaciones; comprueba la categoría antes de actuar:\n" + "\n".join(lines)
        await self._reply(ctx, text, keep=True)

    @inhouseset.command(name="voicebind")
    async def inhouse_voice_bind(self, ctx: commands.Context, game_id: int, side: str, channel: discord.VoiceChannel) -> None:
        """Vincula una sala incierta tras comprobar su identidad y permisos."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        side = side.casefold()
        try:
            session = await self._identity_call(self.voice.session, guild.id, game_id)
            room = next((item for item in session['rooms'] if item['side'] == side and item['state'] in ('creating', 'uncertain')), None) if session else None
            if not room or channel.guild.id != guild.id or channel.name != room['name'] or channel.category_id != session['category_id']:
                raise VoiceError("Voice room does not match the pending request")
            reservation = await self._identity_call(self.queues.reservation_by_match, guild.id, game_id)
            if not reservation:
                raise VoiceError("Match not found")
            full = await self._identity_call(self.queues.get_reservation, guild.id, reservation['id'])
            members = [guild.get_member(player['user_id']) for player in full['players'] if player['side'] == side and player['user_id']]
            if len(members) != 5 or any(member is None for member in members):
                raise VoiceError("Team members are unavailable")
            default = channel.overwrites_for(guild.default_role)
            if default.view_channel is not False or default.connect is not False:
                raise VoiceError("Voice room permissions are not private")
            for member in members:
                overwrite = channel.overwrites_for(member)
                if overwrite.view_channel is not True or overwrite.connect is not True:
                    raise VoiceError("Voice room permissions do not match the team")
            allowed = {guild.default_role.id, guild.me.id, *(member.id for member in members)}
            if any(target.id not in allowed and (overwrite.view_channel is True or overwrite.connect is True) for target, overwrite in channel.overwrites.items()):
                raise VoiceError("Voice room permissions are not private")
            await self._identity_call(self.voice.bind_verified, guild.id, game_id, side, room['name'], channel.id, ctx.author.id)
            self._schedule_voice(guild, game_id)
            await self._reply(ctx, "Sala verificada y vinculada. El bot continuará su recuperación.")
        except (VoiceError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, VoiceError) else "No se pudo vincular la sala.")

    @inhouseset.command(name="season_end")
    async def inhouse_season_end(self, ctx: commands.Context) -> None:
        """Solicita confirmación para cerrar la temporada activa."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        seasons = await self._identity_call(self.seasons.list, guild.id)
        current = next((season for season in seasons if season["status"] == "active"), None)
        if current is None:
            await self._reply(ctx, _("There is no active season"))
            return
        name = discord.utils.escape_markdown(current["name"])
        await self._reply(ctx, f"¿Cerrar la temporada #{current['id']} · {name}? El MMR se conservará.", view=CloseSeasonView(self, guild.id, current["id"], ctx.author.id), keep=True)

    @inhouse.command(name="list")
    async def inhouse_list(self, ctx: commands.Context) -> None:
        """Muestra las colas abiertas del servidor."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        queues = [q for q in await self._identity_call(self.queues.list_queues, guild.id) if q["enabled"] and q["schedule_open"]]
        lines = []
        for item in queues[:25]:
            name = discord.utils.escape_markdown(item["name"])
            if item["message_id"]:
                link = f"https://discord.com/channels/{guild.id}/{item['channel_id']}/{item['message_id']}"
                name = f"[{name}]({link})"
            lines.append(f"#{item['id']} · {name} · <#{item['channel_id']}>")
        await self._reply(ctx, embed=discord.Embed(title=_("Inhouse queues"), description="\n".join(lines) or "—", colour=COLOR_TEAM), view=InhouseCenterView(self, ctx.author.id))

    @inhouse.command(name="join")
    async def inhouse_join(self, ctx: commands.Context, primary: str, queue_id: Optional[int] = None,
                           secondary: Optional[str] = None, fill: bool = False) -> None:
        """Únete a una cola con posición principal y secundaria opcional."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            queue_id = queue_id or await self._identity_call(self.queues.queue_by_channel, guild.id, ctx.channel.id)
            primary = primary.casefold()
            roles = getattr(ctx.author, 'roles', None)
            await self._identity_call(self.queues.join, guild.id, queue_id, ctx.author.id, None if primary == "fill" else primary,
                                      secondary.casefold() if secondary else None, fill or primary == "fill", None, False,
                                      tuple(role.id for role in roles) if roles is not None else None)
            await self._refresh_inhouse_queue(guild, queue_id)
            await self._inhouse_try_reserve(guild, queue_id)
            await self._reply(ctx, _("Queue preferences saved."))
        except (QueueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."))

    @inhouse.command(name="leave")
    async def inhouse_leave(self, ctx: commands.Context, queue_id: Optional[int] = None) -> None:
        """Abandona una cola de espera."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            queue_id = queue_id or await self._identity_call(self.queues.queue_by_channel, guild.id, ctx.channel.id)
            await self._identity_call(self.queues.leave, guild.id, queue_id, ctx.author.id)
            await self._refresh_inhouse_queue(guild, queue_id)
            await self._reply(ctx, _("You left the queue."))
        except (QueueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."))

    @inhouseset.command(name="manage")
    async def inhouse_manage(self, ctx: commands.Context, queue_id: Optional[int] = None, abierta: Optional[bool] = None,
                             tiempo_confirmacion: Optional[int] = None, cancelar_confirmaciones: bool = True) -> None:
        """Abre el panel general o el de una cola por su ID. Usa open y close para abrir o cerrar."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            if queue_id is None:
                embed, view = await self._inhouse_admin_home_page(guild.id, ctx.author.id)
                await self._reply(ctx, embed=embed, view=view, keep=True)
                return
            if abierta is None and tiempo_confirmacion is None:
                embed, view = await self._inhouse_build_manage_panel(guild.id, queue_id, ctx.author.id)
                await self._reply(ctx, embed=embed, view=view, keep=True)
                return
            failures = await self._inhouse_configure_queue(guild, queue_id, abierta, tiempo_confirmacion, cancelar_confirmaciones, ctx.author.id)
            if failures:
                await self._reply(ctx, _("Queue settings saved, but some Discord messages could not be updated."))
                return
            message = f"La cola #{queue_id} se ha {'abierto' if abierta else 'cerrado'}." if abierta is not None else f"El tiempo para confirmar una partida se ha cambiado a {tiempo_confirmacion} segundos."
            if abierta:
                queue = await self._identity_call(self.queues.get_queue, guild.id, queue_id)
                if queue['suspended']:
                    message += " Permanece suspendida."
                elif not queue['schedule_open']:
                    message += " No admite inscripciones hasta su horario."
            await self._reply(ctx, message)
        except (QueueError, sqlite3.Error) as exc:
            await self._reply(ctx, f"No existe una cola activa con el ID {queue_id}." if isinstance(exc, QueueError) and str(exc) == 'Queue not found' else _(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."))

    @inhouseset.command(name="configure")
    async def inhouse_configure(self, ctx: commands.Context, queue_id: int) -> None:
        """Abre la configuración de una cola."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            embed, view = await self._inhouse_build_manage_panel(guild.id, queue_id, ctx.author.id)
            await self._reply(ctx, embed=embed, view=view, keep=True)
        except QueueError:
            await self._reply(ctx, f"No existe una cola activa con el ID {queue_id}.")
        except sqlite3.Error:
            await self._reply(ctx, "No se pudo abrir la configuración de la cola.")

    async def _inhouse_semantic_queue_command(self, ctx, queue_id, enabled):
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            failures = await self._inhouse_configure_queue(guild, queue_id, enabled, None, True, ctx.author.id)
            message = f"La cola #{queue_id} se ha {'abierto' if enabled else 'cerrado'}."
            if enabled:
                queue = await self._identity_call(self.queues.get_queue, guild.id, queue_id)
                if queue['suspended']:
                    message += " Permanece suspendida."
                elif not queue['schedule_open']:
                    message += " No admite inscripciones hasta su horario."
            if failures:
                message += " El cambio está guardado, pero no se pudieron actualizar algunos mensajes de Discord."
            await self._reply(ctx, message)
        except QueueError as exc:
            await self._reply(ctx, f"No existe una cola activa con el ID {queue_id}." if str(exc) == 'Queue not found' else _(str(exc)))
        except sqlite3.Error:
            await self._reply(ctx, "No se pudo actualizar la cola.")

    @inhouseset.command(name="open")
    async def inhouse_open(self, ctx: commands.Context, queue_id: int) -> None:
        """Abre una cola para nuevas inscripciones."""
        await self._inhouse_semantic_queue_command(ctx, queue_id, True)

    @inhouseset.command(name="close")
    async def inhouse_close(self, ctx: commands.Context, queue_id: int) -> None:
        """Cierra una cola y cancela las confirmaciones pendientes."""
        await self._inhouse_semantic_queue_command(ctx, queue_id, False)

    @inhouse.command(name="duo_disband")
    async def inhouse_duo_disband(self, ctx: commands.Context, queue_id: Optional[int] = None) -> None:
        """Abandona tu dúo y continúa esperando en solitario."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            queue_id = queue_id or await self._identity_call(self.queues.queue_by_channel, guild.id, ctx.channel.id)
            await self._identity_call(self.queues.dissolve_duo, guild.id, queue_id, ctx.author.id)
            await self._refresh_inhouse_queue(guild, queue_id)
            await self._inhouse_try_reserve(guild, queue_id)
            await self._reply(ctx, _("Duo dissolved; you are waiting alone."))
        except (QueueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."))

    @inhouse.command(name="ready")
    async def inhouse_ready(self, ctx: commands.Context, reservation_id: int, accept: bool = True) -> None:
        """Confirma o rechaza una comprobación de disponibilidad."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            result = await self._inhouse_apply_ready(guild, reservation_id, ctx.author.id, accept)
            reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation_id)
            if result["status"] == "started":
                try:
                    thread_id = await self._inhouse_open_lobby(guild, reservation_id)
                    await self._reply(ctx, _("Match ready: <#{thread}>.").format(thread=thread_id))
                except (QueueError, sqlite3.Error, discord.HTTPException):
                    log.exception("Match created but lobby setup failed")
                    await self._reply(ctx, _("Match created, but lobby setup failed. Use /inhouse lobby {id}.").format(id=reservation_id))
            else:
                await self._reply(ctx, _("Ready check cancelled.") if result["status"] == "cancelled" else _("You are ready."))
        except (QueueError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the queue."))

    @inhouseset.command(name="dequeue")
    async def inhouse_dequeue(self, ctx: commands.Context, queue_id: int, member: discord.Member) -> None:
        """Retira a un jugador de la cola o de una confirmación pendiente."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            failures = await self._inhouse_remove_player(guild, queue_id, member.id, ctx.author.id)
            message = _("Player removed from queue.")
            if failures:
                message += " No se pudieron actualizar algunos mensajes de Discord."
            await self._reply(ctx, message)
        except (QueueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."))

    @inhouseset.command(name="suspend")
    async def inhouse_suspend(self, ctx: commands.Context, member: discord.Member, minutes: int, *, reason: str) -> None:
        """Moderación: suspende temporalmente la participación."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not await self.bot.is_mod(ctx.author):
            await self._reply(ctx, _("Only staff can manage suspensions."))
            return
        if not await self._can_moderate_target(guild, ctx.author, member):
            await self._reply(ctx, _("You cannot moderate this member."))
            return
        try:
            case = await self._suspend_player(guild, member.id, ctx.author.id, reason, minutes * 60)
            await self._reply(ctx, _("Suspension #{id} created.").format(id=case["id"]))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Could not create suspension."))

    @inhouseset.command(name="unsuspend")
    async def inhouse_unsuspend(self, ctx: commands.Context, case_id: int, *, reason: str) -> None:
        """Moderación: retira una suspensión activa."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not await self.bot.is_mod(ctx.author):
            await self._reply(ctx, _("Only staff can manage suspensions."))
            return
        try:
            case = await self._identity_call(self.moderation.get_case, guild.id, case_id)
            target = guild.get_member(case["user_id"]) if case and case["user_id"] else None
            if not target or not await self._can_moderate_target(guild, ctx.author, target):
                await self._reply(ctx, _("You cannot moderate this member."))
                return
            await self._identity_call(self.moderation.revoke, guild.id, case_id, ctx.author.id, reason)
            await self._reply(ctx, _("Suspension revoked."))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Could not revoke suspension."))

    @inhouse.command(name="lobby")
    async def inhouse_lobby(self, ctx: commands.Context, reservation_id: int) -> None:
        """Recupera el lobby privado de una partida Inhouse."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation_id)
            if ctx.author.id not in [p["user_id"] for p in reservation["players"]] and not await self.bot.is_mod(ctx.author):
                raise QueueError("Only match participants or staff can recover the lobby")
            thread_id = await self._inhouse_open_lobby(guild, reservation_id)
            await self._reply(ctx, _("Match ready: <#{thread}>.").format(thread=thread_id))
        except (QueueError, sqlite3.Error, discord.HTTPException) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not open private inhouse lobby."))

    @inhouse.command(name="history")
    async def inhouse_history(self, ctx: commands.Context) -> None:
        """Muestra tu historial de partidas Inhouse."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        embed = await self._inhouse_history_embed(guild.id, ctx.author.id)
        await self._reply(ctx, embed=embed)

    async def _inhouse_history_embed(self, guild_id, user_id):
        rows = await self._identity_call(self.matches.player_history, guild_id, user_id, "inhouse")
        lines = []
        for row in rows[:20]:
            state = row['result_state']
            if state == 'confirmed':
                result = 'Victoria' if row['winner'] == row['side'] else 'Derrota'
            else:
                result = {'none': 'En curso', 'pending': 'Resultado pendiente', 'disputed': 'En disputa', 'void': 'Anulada'}.get(state, 'Estado desconocido')
            line = f"#{row['id']} · {result} · {self.position_icon(row['lane'])} {row['lane'].upper()}"
            count, kills, deaths, assists = _known_kda([row])
            if count:
                line += f" · {kills}/{deaths}/{assists}"
            if row.get("duration_seconds"):
                duration = row["duration_seconds"]
                line += f" · {duration // 60}:{duration % 60:02d}"
            lines.append(line)
        return discord.Embed(title=_("Inhouse history"), description="\n".join(lines) or "—", colour=COLOR_TEAM)

    async def inhouse_lobby_shortcut(self, interaction, action):
        try:
            reservation = await self._inhouse_lobby_match(interaction)
            if interaction.user.id not in [p['user_id'] for p in reservation['players']]:
                raise QueueError("Only match participants can use these lobby shortcuts")
            scope = reservation['rating_scope_id'] if reservation['rating_scope_id'] is not None else 0
            if action == 'profile':
                embed = await self._inhouse_profile_embed(interaction.guild.id, interaction.user, scope)
                await interaction.followup.send(embed=embed, ephemeral=True)
            elif action == 'history':
                embed = await self._inhouse_history_embed(interaction.guild.id, interaction.user.id)
                await interaction.followup.send(embed=embed, ephemeral=True)
            elif action == 'ranking':
                embed = await self._inhouse_ranking_embed(interaction.guild.id, scope, 0)
                following = await self._identity_call(self.ratings.leaderboard, interaction.guild.id, scope, 1, 10)
                view = PersonalRankingView(self, interaction.guild.id, interaction.user.id, bool(following), scope)
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            else:
                raise QueueError("Unknown lobby action")
        except QueueError as exc:
            await interaction.followup.send(content=_(str(exc)), ephemeral=True)
        except (sqlite3.Error, ValueError, discord.HTTPException):
            log.warning("Could not open inhouse lobby shortcut")
            await interaction.followup.send(content="No se pudo abrir esta información. Inténtalo de nuevo.", ephemeral=True)

    @inhouse.command(name="profile")
    async def inhouse_profile(self, ctx: commands.Context, member: Optional[discord.Member] = None, scope: int = 0, page: int = 1) -> None:
        """Muestra un perfil competitivo y sus cambios de MMR."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        member = member or ctx.author
        embed = await self._inhouse_profile_embed(guild.id, member, scope, page)
        await self._reply(ctx, embed=embed)

    async def _inhouse_profile_embed(self, guild_id, member, scope=0, page=1):
        profile = await self._identity_call(self.ratings.profile, guild_id, member.id, scope, max(0, page - 1))
        embed = discord.Embed(title=_("Inhouse profile · {name}").format(name=member.display_name), colour=COLOR_TEAM)
        if not profile:
            embed.description = _("No competitive games yet.")
        else:
            rate = 100 * profile["wins"] / profile["games"]
            embed.description = _("**{rating:.0f} MMR** · {games} games\n{wins} wins · {losses} losses · {rate:.1f}% win rate\nStreak: {streak:+d}").format(**profile, rate=rate)
            lines = [f"#{row['game_id']} · {row['delta']:+.1f} → {row['after']:.0f}" for row in profile["history"][:10]]
            embed.add_field(name=_("Recent rating changes"), value="\n".join(lines) or "—", inline=False)
        rows = await self._identity_call(self.matches.player_history, guild_id, member.id, "inhouse")
        count, kills, deaths, assists = _known_kda(rows)
        if count:
            embed.add_field(name=_("Available statistics · all Inhouses"), value=_("{count} games · K/D/A {kills}/{deaths}/{assists}").format(count=count, kills=kills, deaths=deaths, assists=assists), inline=False)
        embed.set_footer(text=f"{'MMR global' if scope == 0 else f'MMR independiente · Cola #{scope}'} · Página {max(1, page)}")
        return embed

    @inhouse.command(name="ranking")
    async def inhouse_ranking(self, ctx: commands.Context, page: int = 1, scope: int = 0) -> None:
        """Muestra una página de la clasificación Inhouse."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await self._reply(ctx, embed=await self._inhouse_ranking_embed(guild.id, scope, max(0, page - 1)))

    @inhouse.command(name="seasons")
    async def inhouse_seasons(self, ctx: commands.Context) -> None:
        """Muestra las temporadas de Inhouses del servidor."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        seasons = await self._identity_call(self.seasons.list, guild.id)
        lines = [f"#{season['id']} · {discord.utils.escape_markdown(season['name'])} · {'Activa' if season['status'] == 'active' else 'Cerrada'} · <t:{season['started_at']}:d>" for season in seasons[:25]]
        await self._reply(ctx, embed=discord.Embed(title="🏆 Temporadas de Inhouses", description="\n".join(lines) or "Todavía no hay temporadas.", colour=COLOR_TEAM))

    @inhouse.command(name="season")
    async def inhouse_season(self, ctx: commands.Context, season_id: Optional[int] = None, scope: int = 0, page: int = 1) -> None:
        """Muestra la clasificación de una temporada."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            if season_id is None:
                seasons = await self._identity_call(self.seasons.list, guild.id)
                if not seasons:
                    raise SeasonError("Season not found")
                season_id = seasons[0]["id"]
            season = await self._identity_call(self.seasons.get, guild.id, season_id)
            page = max(1, page)
            embed = await self._inhouse_season_embed(guild.id, season, scope, page)
            await self._reply(ctx, embed=embed)
        except (SeasonError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, SeasonError) else "No se pudo consultar la temporada.")

    async def _inhouse_season_embed(self, guild_id, season, scope=0, page=1):
        rows = await self._identity_call(self.seasons.leaderboard, guild_id, season['id'], scope, 10, (page - 1) * 10)
        lines = []
        for index, row in enumerate(rows, start=(page - 1) * 10 + 1):
            rate = 100 * row["wins"] / row["games"]
            lines.append(f"**#{index}** <@{row['user_id']}> · **{row['rating']:.0f} MMR**\n{row['wins']}V / {row['losses']}D · {rate:.0f}%")
        title = f"🏆 {discord.utils.escape_markdown(season['name'])} · #{season['id']}"
        embed = discord.Embed(title=title, description="\n\n".join(lines) or "Todavía no hay partidas competitivas confirmadas.", colour=COLOR_TEAM)
        embed.set_footer(text=f"Ámbito {scope} · Página {page} · {'Activa' if season['status'] == 'active' else 'Cerrada'}")
        return embed

    @inhouseset.command(name="ranking_post")
    async def inhouse_ranking_post(self, ctx: commands.Context, scope: int = 0, channel: Optional[discord.TextChannel] = None) -> None:
        """Publica una clasificación persistente y paginada."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        await ctx.defer(ephemeral=True)
        posted = None
        try:
            target = channel or ctx.channel
            posted = await target.send(embed=await self._inhouse_ranking_embed(guild.id, scope, 0), view=RankingView(self))
            await self._identity_call(self.ratings.set_board, guild.id, target.id, posted.id, scope)
            await self._reply(ctx, _("Leaderboard posted."))
        except (sqlite3.Error, discord.HTTPException):
            if posted:
                try:
                    await posted.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable unbound leaderboard")
            await self._reply(ctx, _("Could not post leaderboard."))

    @inhouseset.command(name="rating_scope")
    async def inhouse_rating_scope(self, ctx: commands.Context, queue_id: int, independent: bool) -> None:
        """Elige el ámbito de MMR para las próximas partidas de una cola."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            await self._identity_call(self.ratings.set_queue_scope, guild.id, queue_id, independent, ctx.author.id)
            await self._refresh_inhouse_queue(guild, queue_id)
            await self._reply(ctx, _("Rating scope updated for future games."))
        except (ValueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, ValueError) else _("Could not update rating settings."))

    @inhouseset.command(name="ranking_remove")
    async def inhouse_ranking_remove(self, ctx: commands.Context, message_id: int) -> None:
        """Deja de actualizar una clasificación persistente."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            board = await self._identity_call(self.ratings.remove_board, guild.id, message_id)
            channel = guild.get_channel(board["channel_id"])
            if channel:
                try:
                    message = await channel.fetch_message(message_id)
                    await message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable removed leaderboard %s", message_id)
            await self._reply(ctx, _("Leaderboard removed."))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Leaderboard not found."))

    @inhouseset.command(name="rating_config")
    async def inhouse_rating_config(self, ctx: commands.Context, scope: int, initial: float = 1000.0,
                                    k: float = 32.0, placement_k: float = 64.0, placement_games: int = 10,
                                    scale: float = 400.0) -> None:
        """Configura las reglas de MMR para futuras partidas."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            await self._identity_call(self.ratings.configure, guild.id, scope, initial, k, placement_k, placement_games, scale, ctx.author.id)
            await self._reply(ctx, _("Rating rules saved for future games."))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Could not update rating settings."))

    @inhouse.command(name="active")
    async def inhouse_active(self, ctx: commands.Context) -> None:
        """Busca tus confirmaciones y lobbies activos."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        rows = await self._identity_call(self.queues.player_reservations, guild.id, ctx.author.id)
        lines = [_("Reservation #{id} · {status} · use /inhouse lobby {id} when started").format(id=row["id"], status=row["status"]) for row in rows]
        await self._reply(ctx, embed=discord.Embed(title=_("Your active inhouses"), description="\n".join(lines) or "—", colour=COLOR_TEAM))

    @inhouseset.command(name="restore")
    async def inhouse_restore(self, ctx: commands.Context, queue_id: int) -> None:
        """Moderación: restaura el mensaje de una cola."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        await ctx.defer(ephemeral=True)
        try:
            await self._inhouse_restore_queue(guild, queue_id)
            await self._reply(ctx, _("Queue message restored."))
        except (QueueError, sqlite3.Error, discord.HTTPException) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not restore the queue message."))

    @inhouse.command(name="result")
    async def inhouse_result(self, ctx: commands.Context, winner: str) -> None:
        """Propón el equipo ganador de la partida actual."""
        await ctx.defer(ephemeral=True)
        try:
            reservation = await self._inhouse_lobby_match(ctx)
            await self._identity_call(self.matches.report, ctx.guild.id, reservation["match_id"], ctx.author.id, winner.casefold())
            await self._inhouse_refresh_lobby(ctx.guild, reservation["id"])
            await ctx.channel.send(_("Side {side} is proposed as winner. The opposing side must confirm or dispute.").format(side=winner.upper()))
            await self._reply(ctx, _("Result proposed; awaiting the opposing side."))
        except (QueueError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the match."))

    @inhouse.command(name="decision")
    async def inhouse_decision(self, ctx: commands.Context, accept: bool) -> None:
        """Confirma o disputa el resultado actual."""
        await ctx.defer(ephemeral=True)
        try:
            reservation = await self._inhouse_lobby_match(ctx)
            pending = await self._identity_call(self.matches.pending_result, ctx.guild.id, reservation["match_id"])
            if not pending or pending["state"] != "pending":
                raise MatchError("No result is awaiting confirmation")
            await self._identity_call(self.matches.respond, ctx.guild.id, reservation["match_id"], ctx.author.id, pending["report_id"], accept)
            await self._inhouse_refresh_lobby(ctx.guild, reservation["id"])
            message = _("Result confirmed.") if accept else _("Result disputed; staff must resolve it.")
            if accept:
                await self._inhouse_announce_result(ctx.channel, reservation)
            else:
                await ctx.channel.send(message)
            await self._reply(ctx, message)
        except (QueueError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not update the match."))

    @inhouse.command(name="photo")
    async def inhouse_photo(self, ctx: commands.Context, url: Optional[str] = None,
                            attachment: Optional[discord.Attachment] = None) -> None:
        """Adjunta una captura a la partida Inhouse actual."""
        await ctx.defer(ephemeral=True)
        try:
            reservation = await self._inhouse_lobby_match(ctx)
            if ctx.channel.type != discord.ChannelType.private_thread:
                raise QueueError("A private inhouse lobby is required")
            members = await self._identity_call(self.queues.get_reservation, ctx.guild.id, reservation["id"])
            staff = await self.bot.is_mod(ctx.author)
            if not staff and ctx.author.id not in [p["user_id"] for p in members["players"]]:
                raise QueueError("Only match participants or staff can add screenshots")
            if attachment is None and ctx.message is not None and getattr(ctx.message, "attachments", None):
                attachment = ctx.message.attachments[0]
            if attachment is None and not (url or "").startswith("https://"):
                raise QueueError("Use an HTTPS image URL or attachment")
            embed = discord.Embed(title=_("Inhouse match #{id}").format(id=reservation["match_id"]), colour=COLOR_TEAM)
            if attachment:
                file = await attachment.to_file()
                embed.set_image(url=f"attachment://{file.filename}")
                posted = await ctx.channel.send(embed=embed, file=file)
                photo_url = posted.attachments[0].url
            else:
                embed.set_image(url=url)
                posted = await ctx.channel.send(embed=embed)
                photo_url = url
            try:
                await self._identity_call(self.matches.add_photo, ctx.guild.id, reservation["match_id"], ctx.author.id, ctx.channel.id, posted.id, photo_url, staff)
            except Exception:
                try:
                    await posted.delete()
                except discord.HTTPException:
                    log.warning("Could not remove unrecorded inhouse screenshot")
                raise
            await self._reply(ctx, _("Screenshot saved."))
        except (QueueError, MatchError, sqlite3.Error, discord.HTTPException) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (QueueError, MatchError)) else _("Could not save screenshot."))

    @inhouseset.command(name="void")
    async def inhouse_void(self, ctx: commands.Context, game_id: int, *, reason: str) -> None:
        """Moderación: anula una partida Inhouse."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not await self.bot.is_mod(ctx.author):
            await self._reply(ctx, _("Only staff can void a started game"))
            return
        try:
            game = await self._identity_call(self.matches.get_match, guild.id, game_id)
            if game["mode"] != "inhouse":
                raise MatchError("Game not found")
            await self._identity_call(self.matches.staff_void, guild.id, game_id, ctx.author.id, reason)
            self._schedule_voice(guild, game_id)
            try:
                failures = await self._inhouse_refresh_corrected_result(guild, game_id)
                if failures:
                    await self._reply(ctx, _("Result saved, but some Discord messages could not be updated."))
                    return
            except (sqlite3.Error, discord.HTTPException):
                log.exception("Result cancelled but Discord refresh failed")
            await self._reply(ctx, _("Game cancelled without a winner."))
        except (MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, MatchError) else _("Could not update the match."))

    @inhouseset.command(name="correct")
    async def inhouse_correct(self, ctx: commands.Context, game_id: int, winner: str, *, reason: str) -> None:
        """Moderación: resuelve o corrige un resultado Inhouse."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not await self.bot.is_mod(ctx.author):
            await self._reply(ctx, _("Only staff can correct a result"))
            return
        try:
            game = await self._identity_call(self.matches.get_match, guild.id, game_id)
            if game["mode"] != "inhouse":
                raise MatchError("Game not found")
            await self._identity_call(self.matches.staff_result, guild.id, game_id, ctx.author.id, winner.casefold(), reason)
            self._schedule_voice(guild, game_id)
            try:
                failures = await self._inhouse_refresh_corrected_result(guild, game_id)
                if failures:
                    await self._reply(ctx, _("Result saved, but some Discord messages could not be updated."))
                    return
            except (sqlite3.Error, discord.HTTPException):
                log.exception("Result corrected but Discord refresh failed")
            await self._reply(ctx, _("Result recorded for game #{id}.").format(id=game_id))
        except (MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, MatchError) else _("Could not update the match."))
