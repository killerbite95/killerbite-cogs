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


class InhouseCenterView(discord.ui.View):
    def __init__(self, cog, user_id):
        super().__init__(timeout=180)
        self.cog, self.user_id = cog, user_id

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


class DeleteQueueView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id):
        super().__init__(timeout=60)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id

    @discord.ui.button(label="Confirmar eliminación", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.stop()
        try:
            failures = await self.cog._inhouse_delete_queue(interaction.guild, self.queue_id, interaction.user.id)
            message = "Cola eliminada. Se conserva el historial competitivo."
            if failures:
                message += " No se pudieron actualizar algunos mensajes de Discord; revisa los permisos."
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
        self.stop()
        await interaction.response.edit_message(content="Eliminación cancelada.", view=None)


@cog_i18n(_)
class Inhouses(InhouseIntegration, commands.Cog):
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
        self.queues = QueueStore(path, MatchStore.create_inhouse_in_transaction, self.ratings, self.moderation)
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
        self.position_icons = PositionIcons()
        self._views = []
        self._identity_views = weakref.WeakSet()
        self._identity_active = False
        self._recovery_task = None
        self._icon_task = None

    async def cog_load(self):
        for store in (self.identity, self.schema, self.queues, self.ratings, self.moderation, self.arencup_store, self.nan_store, self.nan_global):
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
        for view in self._views:
            view.stop()
        self._views.clear()
        for view in list(self._identity_views):
            view.stop()
        self._identity_views.clear()

    async def red_delete_data_for_user(self, *, requester, user_id):
        # Operations use independent short-lived connections and preserve the
        # existing anonymous competitive history as defined by each store.
        for store in (self.nan_store, self.arencup_store, self.queues, self.ratings,
                      self.moderation, self.schema, self.identity):
            await self._identity_call(store.delete_user, user_id)

    async def _load_position_icons(self):
        await self.bot.wait_until_ready()
        while True:
            await self.position_icons.refresh(self.bot)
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
        return {"status": 0, "web_content": {"source": source, "open_queues": sum(bool(q["enabled"]) for q in queues), "active": active}}

    @commands.hybrid_group(name="inhouse")
    async def inhouse(self, ctx: commands.Context) -> None:
        """Consulta y juega partidas Inhouse de League of Legends."""
        if ctx.invoked_subcommand is None:
            guild = await self._require_guild(ctx)
            if guild is None:
                return
            queues = [q for q in await self._identity_call(self.queues.list_queues, guild.id) if q["enabled"]]
            links = []
            for item in queues[:10]:
                name = discord.utils.escape_markdown(item["name"])
                if item["message_id"]:
                    link = f"https://discord.com/channels/{guild.id}/{item['channel_id']}/{item['message_id']}"
                    links.append(f"[{name}]({link})")
                else:
                    links.append(name)
            embed = discord.Embed(title="Inhouses", description="Elige una cola para apuntarte.\n" + ("\n".join(links) or "No hay colas disponibles."), colour=COLOR_TEAM)
            embed.add_field(name="Tu progreso", value="Usa `/inhouse profile`, `/inhouse ranking` o `/inhouse active`.", inline=False)
            await self._reply(ctx, embed=embed, view=InhouseCenterView(self, ctx.author.id))

    @commands.group(name="inhouseset")
    async def inhouseset(self, ctx: commands.Context) -> None:
        """Administra la configuración y moderación de Inhouses."""
        if ctx.invoked_subcommand is None:
            await ctx.send_help()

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
        await self._reply(ctx, f"¿Eliminar la cola #{queue_id} · {name}? Se conservará el historial competitivo.", view=DeleteQueueView(self, guild.id, queue_id, ctx.author.id), keep=True)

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
        lines = [f"#{q['id']} · {discord.utils.escape_markdown(q['name'])} · <#{q['channel_id']}> · {'Abierta' if q['enabled'] else 'Cerrada'}" for q in queues]
        for offset in range(0, max(1, len(lines)), 20):
            await self._reply(ctx, embed=discord.Embed(title="Colas de Inhouses", description="\n".join(lines[offset:offset + 20]) or "No hay colas.", colour=COLOR_TEAM), keep=True)

    @inhouse.command(name="list")
    async def inhouse_list(self, ctx: commands.Context) -> None:
        """Muestra las colas abiertas del servidor."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        queues = [q for q in await self._identity_call(self.queues.list_queues, guild.id) if q["enabled"]]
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
            await self._identity_call(self.queues.join, guild.id, queue_id, ctx.author.id, None if primary == "fill" else primary,
                                      secondary.casefold() if secondary else None, fill or primary == "fill")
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
    async def inhouse_manage(self, ctx: commands.Context, queue_id: int, enabled: Optional[bool] = None,
                             ready_seconds: Optional[int] = None, cancel_pending: bool = True) -> None:
        """Abre, cierra o configura una cola."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            failures = await self._inhouse_configure_queue(guild, queue_id, enabled, ready_seconds, cancel_pending, ctx.author.id)
            if failures:
                await self._reply(ctx, _("Queue settings saved, but some Discord messages could not be updated."))
                return
            await self._reply(ctx, _("Queue settings updated."))
        except (QueueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, QueueError) else _("Could not update the queue."))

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
        """Moderación: retira de una cola a un jugador en espera."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            await self._identity_call(self.queues.leave, guild.id, queue_id, member.id)
            await self._refresh_inhouse_queue(guild, queue_id)
            await self._reply(ctx, _("Player removed from queue."))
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
        rows = await self._identity_call(self.matches.player_history, guild.id, ctx.author.id, "inhouse")
        lines = []
        for row in rows[:20]:
            line = f"#{row['id']} · {row['status']} · {row['side'].upper()}"
            count, kills, deaths, assists = _known_kda([row])
            if count:
                line += f" · {kills}/{deaths}/{assists}"
            if row.get("duration_seconds"):
                duration = row["duration_seconds"]
                line += f" · {duration // 60}:{duration % 60:02d}"
            lines.append(line)
        await self._reply(ctx, embed=discord.Embed(title=_("Inhouse history"), description="\n".join(lines) or "—", colour=COLOR_TEAM))

    @inhouse.command(name="profile")
    async def inhouse_profile(self, ctx: commands.Context, member: Optional[discord.Member] = None, scope: int = 0, page: int = 1) -> None:
        """Muestra un perfil competitivo y sus cambios de MMR."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        member = member or ctx.author
        profile = await self._identity_call(self.ratings.profile, guild.id, member.id, scope, max(0, page - 1))
        embed = discord.Embed(title=_("Inhouse profile · {name}").format(name=member.display_name), colour=COLOR_TEAM)
        if not profile:
            embed.description = _("No competitive games yet.")
        else:
            rate = 100 * profile["wins"] / profile["games"]
            embed.description = _("**{rating:.0f} MMR** · {games} games\n{wins} wins · {losses} losses · {rate:.1f}% win rate\nStreak: {streak:+d}").format(**profile, rate=rate)
            lines = [f"#{row['game_id']} · {row['delta']:+.1f} → {row['after']:.0f}" for row in profile["history"][:10]]
            embed.add_field(name=_("Recent rating changes"), value="\n".join(lines) or "—", inline=False)
        rows = await self._identity_call(self.matches.player_history, guild.id, member.id, "inhouse")
        count, kills, deaths, assists = _known_kda(rows)
        if count:
            embed.add_field(name=_("Available statistics · all Inhouses"), value=_("{count} games · K/D/A {kills}/{deaths}/{assists}").format(count=count, kills=kills, deaths=deaths, assists=assists), inline=False)
        embed.set_footer(text=_("Scope {scope} · Page {page}").format(scope=scope, page=max(1, page)))
        await self._reply(ctx, embed=embed)

    @inhouse.command(name="ranking")
    async def inhouse_ranking(self, ctx: commands.Context, page: int = 1, scope: int = 0) -> None:
        """Muestra una página de la clasificación Inhouse."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await self._reply(ctx, embed=await self._inhouse_ranking_embed(guild.id, scope, max(0, page - 1)))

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
