"""
Scrims LoL - board de scrims por servidor.

Equipos con capitan, roster de titulares y suplentes, y board de scrims:
posts de equipo, mix o abierto, apuntados, TTL, hilo privado al cerrar el
emparejamiento, cierre con marcador obligatorio y fotos opcionales por partida.

Modelo de un scrim::

    scrim = {
        "id": int,
        "author_id": int,
        "channel_id": int,
        "message_id": int | None,
        "side": {"kind": "team" | "mix" | "open", "team_id": int | None,
                  "label": str, "signups": {role: int, ...}},
        "looks_for": "team" | "mix" | "open",
        "start": int,                       # timestamp UTC
        "bo": int,                          # 1, 3 o 5
        "fearless": bool,
        "tier_min": str,
        "tier_max": str,
        "contact": str,
        "status": "open" | "matched" | "closed" | "cancelled" | "expired",
        "rival": {..} | None,               # mismo formato que "side"
        "score": {"us": int, "them": int} | None,
        "photos": [{"game": int, "channel_id": int, "message_id": int, "url": str}],
        "thread_id": int | None,
        "created_at": int,
    }

El registro depende del tipo de lado: un lado de equipo se guarda como equipo
(no importa quien jugo, representa al equipo), y un lado mixto o abierto se
guarda con los apuntados uno por rol (top, jungla, mid, adc o support). Las
fotos son opcionales y solo sirven como prueba.

Comandos: /scrims create, /scrims list, /scrims info, /scrims join,
/scrims leave, /scrims close, /scrims cancel, /scrims photo y /scrims team ...
Los mensajes de gestion son privados (efimeros en slash, borrados en prefijo);
solo el post de la scrim se publica en el canal.

By Killerbite95
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import sqlite3
import time
import weakref
from collections import defaultdict
from functools import wraps
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.i18n import Translator, cog_i18n, set_contextual_locales_from_guild

from .dashboard_integration import DashboardIntegration
from .arencup_client import ArenCupClient, red_token_provider, build_bo1_payload
from .arencup_coordinator import ArenCupCoordinator
from .arencup_store import ArenCupStore
from .nan_store import NanStore
from .nan_client import NanClient, NanError, image_type as nan_image_type, red_token_provider as nan_token_provider
from .nan_consensus import consensus as nan_consensus, sanitize_observation as nan_sanitize
from .nan_processor import NanProcessor
from .nan_identity import match_observation as nan_match_observation
from .identity_store import IdentityStore
from .identity_panel import IdentityPanel, profile_embed
from .identity_service import IdentityService
from .training_store import TrainingStore, TrainingError
from .match_store import MatchStore, MatchError
from .queue_store import QueueStore, QueueError
from .inhouse_integration import InhouseIntegration
from .inhouse_ui import SetupView, QueueView, DuoInviteView, ReadyView, InhouseLobbyView, RankingView
from .rating_math import RatingRules, rate_match
from .rating_store import RatingStore
from .moderation_store import ModerationStore
from .training_ui import TrainingPostView, EncounterView, ResultChoice, ResultDecisionView, LineupView
from .credential_modal import CredentialModal, SERVICES as CREDENTIAL_SERVICES
from .position_icons import PositionIcons

_ = Translator("ScrimsLoL", __file__)
log = logging.getLogger("red.killerbite-cogs.scrims_lol")

MAX_TEAM_NAME = 32
MAX_TEAM_TAG = 8
MAX_MEMBERS = 15
STARTER_SLOTS = 5
MEMBERSHIP_ROLES = ("player", "sub")
ROLE_LABELS = {"player": "Player", "sub": "Sub"}
LANE_ROLES = ("top", "jungle", "mid", "adc", "support")
LANE_EMOJI = {"top": "🗡️", "jungle": "🌲", "mid": "🔮", "adc": "🏹", "support": "🛡️"}

SIDE_KINDS = ("team", "mix", "open")
GRACE_SECONDS = 3 * 3600
PRIVATE_DELETE_AFTER = 20.0

COLOR_TEAM = discord.Color.from_rgb(0xC8, 0xAA, 0x6E)
COLOR_DANGER = discord.Color.from_rgb(0xE8, 0x4A, 0x4A)
COLOR_MATCHED = discord.Color.from_rgb(0x4A, 0xE8, 0x8A)
COLOR_MUTED = discord.Color.from_rgb(0x9A, 0x9A, 0x9A)
STATUS_COLORS = {
    "open": COLOR_TEAM,
    "matched": COLOR_MATCHED,
    "closed": COLOR_MUTED,
    "cancelled": COLOR_DANGER,
    "expired": COLOR_MUTED,
}


def _known_kda(rows):
    values = []
    for row in rows:
        if row.get("status") == "void":
            continue
        stats = row.get("player_stats")
        if isinstance(stats, dict) and all(isinstance(stats.get(key), int) and not isinstance(stats[key], bool) and stats[key] >= 0 for key in ("kills", "deaths", "assists")):
            values.append(stats)
    return (len(values), *(sum(item[key] for item in values) for key in ("kills", "deaths", "assists")))

_WHEN_TIME = re.compile(r"^(\d{1,2}):(\d{2})$")
_WHEN_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$")
_WHEN_DATE = re.compile(r"^(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\s+(\d{1,2}):(\d{2})$")
_WHEN_HOURS = re.compile(r"^(\d+)h(\d{1,2})?$")
_WHEN_MINUTES = re.compile(r"^(\d+)m?$")
_SCORE = re.compile(r"^\s*(\d{1,2})\s*[-:x]\s*(\d{1,2})\s*$")


def _bar(filled: int, total: int = STARTER_SLOTS) -> str:
    filled = max(0, min(filled, total))
    return "▰" * filled + "▱" * (total - filled)


def _role_label(role: str) -> str:
    return _(ROLE_LABELS.get(role, "Player"))


def _lane_label(lane: str) -> str:
    labels = {"top": _("Top"), "jungle": _("Jungle"), "mid": _("Mid"), "adc": _("ADC"), "support": _("Support")}
    return labels.get(lane, _("Top"))


def _signups_of(side: Optional[dict]) -> Dict[str, int]:
    raw = (side or {}).get("signups")
    if isinstance(raw, dict):
        return {lane: int(uid) for lane, uid in raw.items() if lane in LANE_ROLES}
    return {}


def joinable_slots(scrim: dict) -> List[Tuple[str, str]]:
    """Devuelve los huecos libres como pares (lado, rol): ('side', 'top'), ('rival', 'mid'), ..."""
    slots: List[Tuple[str, str]] = []
    side = scrim.get("side") or {}
    rival = scrim.get("rival") or {}
    if side.get("kind") in ("mix", "open"):
        taken = set(_signups_of(side))
        for lane in LANE_ROLES:
            if lane not in taken:
                slots.append(("side", lane))
    if scrim.get("looks_for") in ("mix", "open"):
        taken = set(_signups_of(rival))
        for lane in LANE_ROLES:
            if lane not in taken:
                slots.append(("rival", lane))
    return slots


def _clean(value: str) -> str:
    return " ".join(str(value).split())


def _parse_when(value: str, tz: str = "UTC") -> int:
    """Convierte +90, +2h30, 21:00, 15/11 21:00 o 2026-11-15 21:00 a epoch UTC."""
    raw = value.strip().lower()
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = datetime.timezone.utc

    if raw.startswith("+"):
        body = raw[1:].replace(" ", "")
        if "h" in body:
            match = _WHEN_HOURS.fullmatch(body)
            if not match:
                raise ValueError("when")
            minutes = int(match.group(1)) * 60 + int(match.group(2) or 0)
        else:
            match = _WHEN_MINUTES.fullmatch(body)
            if not match:
                raise ValueError("when")
            minutes = int(match.group(1))
        if minutes <= 0 or minutes > 60 * 24 * 30:
            raise ValueError("when")
        return int((now + datetime.timedelta(minutes=minutes)).timestamp())

    match = _WHEN_TIME.fullmatch(raw)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour > 23 or minute > 59:
            raise ValueError("when")
        now_local = now.astimezone(zone)
        start = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start <= now_local:
            start += datetime.timedelta(days=1)
        return int(start.timestamp())

    match = _WHEN_ISO.fullmatch(raw)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        hour, minute = int(match.group(4)), int(match.group(5))
        try:
            start = datetime.datetime(year, month, day, hour, minute, tzinfo=zone)
        except ValueError:
            raise ValueError("when")
        return int(start.timestamp())

    match = _WHEN_DATE.fullmatch(raw)
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else now.astimezone(zone).year
        if year < 100:
            year += 2000
        hour, minute = int(match.group(4)), int(match.group(5))
        try:
            start = datetime.datetime(year, month, day, hour, minute, tzinfo=zone)
        except ValueError:
            raise ValueError("when")
        if not match.group(3) and start.timestamp() <= now.timestamp():
            try:
                start = start.replace(year=year + 1)
            except ValueError:
                raise ValueError("when")
        return int(start.timestamp())

    raise ValueError("when")


def _parse_score(value: str) -> Tuple[int, int]:
    match = _SCORE.fullmatch(str(value))
    if not match:
        raise ValueError("score")
    us, them = int(match.group(1)), int(match.group(2))
    if us > 9 or them > 9:
        raise ValueError("score")
    return us, them


def _fmt_when(timestamp: int) -> str:
    return "<t:{ts}:F>".format(ts=int(timestamp))


def _fmt_relative(timestamp: int) -> str:
    return "<t:{ts}:R>".format(ts=int(timestamp))


def _side_kind_label(kind: str) -> str:
    labels = {"team": _("Team"), "mix": _("Mix"), "open": _("Open")}
    return labels.get(kind, _("Mix"))


def _status_label(status: str) -> str:
    labels = {
        "open": _("Open"),
        "matched": _("Matched"),
        "closed": _("Closed"),
        "cancelled": _("Cancelled"),
        "expired": _("Expired"),
    }
    return labels.get(status, status)


def _member_lines(guild: discord.Guild, user_ids: List[str], captain_id: Optional[str] = None) -> str:
    lines: List[str] = []
    for uid in user_ids:
        try:
            member = guild.get_member(int(uid))
        except (TypeError, ValueError):
            member = None
        who = member.mention if member else f"<@{uid}>"
        if captain_id is not None and str(uid) == str(captain_id):
            who = f"{who} 👑"
        lines.append(who)
    return "\n".join(lines) or "—"


def _command_path(ctx: commands.Context, *parts: str) -> str:
    base = f"{ctx.clean_prefix}scrims team"
    return " ".join([base, *parts])


def _scrims_path(ctx: commands.Context, *parts: str) -> str:
    return " ".join([f"{ctx.clean_prefix}scrims", *parts])


def _publication_id(value, namespace):
    """Require the visible namespace before resolving a publication ID."""
    text = str(value).strip()
    prefix = namespace + "-"
    if not text.upper().startswith(prefix):
        return None
    number = text[len(prefix):]
    if not number.isascii() or not number.isdecimal() or len(number) > 18 or int(number) < 1:
        return None
    return int(number)


def _training_thread_command(function):
    """Reject non-private channels before deferring and answer unexpected errors."""
    @wraps(function)
    async def guarded(self, ctx, *args, **kwargs):
        channel = getattr(ctx, "channel", None)
        if not getattr(ctx, "guild", None) or getattr(channel, "type", None) != discord.ChannelType.private_thread:
            await self._reply(ctx, _("Use this in the private Scrim thread."))
            return
        try:
            return await function(self, ctx, *args, **kwargs)
        except Exception as exc:
            log.error("Scrim thread command failed (command=%s, exception=%s)", function.__name__, type(exc).__name__)
            await self._reply(ctx, _("Could not complete the Scrim command. Please try again or contact staff."))
    return guarded


class ScoreModal(discord.ui.Modal):
    """Captura el marcador al cerrar un scrim."""

    def __init__(self, cog: "ScrimsLoL", scrim_id: int) -> None:
        super().__init__(title=_("Close scrim #{id}").format(id=scrim_id))
        self.cog = cog
        self.scrim_id = scrim_id
        self.us = discord.ui.TextInput(label=_("Our maps"), placeholder="2", max_length=1)
        self.them = discord.ui.TextInput(label=_("Their maps"), placeholder="1", max_length=1)
        self.add_item(self.us)
        self.add_item(self.them)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(_("This only works in a server."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, message = await self.cog.apply_close(
            interaction.guild, self.scrim_id, f"{self.us.value}-{self.them.value}", interaction.user
        )
        await interaction.followup.send(message, ephemeral=True)


class ConfirmView(discord.ui.View):
    """Confirmacion de una accion destructiva."""

    def __init__(self, author_id: int, timeout: float = 60.0) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.value: Optional[bool] = None
        self.confirm_button.label = _("Delete")
        self.cancel_button.label = _("Cancel")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(_("This confirmation is not for you."), ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.value = True
        self.stop()
        await interaction.response.defer()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.value = False
        self.stop()
        await interaction.response.defer()


class SlotSelect(discord.ui.Select):
    """Desplegable para elegir lado y rol (línea) al apuntarse a una scrim."""

    def __init__(self, cog: "ScrimsLoL", scrim_id: int, slots: List[Tuple[str, str]]) -> None:
        self.cog = cog
        self.scrim_id = scrim_id
        options = []
        for side_key, lane in slots:
            side_label = _("My side") if side_key == "side" else _("Opponent")
            options.append(
                discord.SelectOption(
                    label="{side} · {lane}".format(side=side_label, lane=_lane_label(lane)),
                    emoji=cog.position_icon(lane),
                    value="{side}:{lane}".format(side=side_key, lane=lane),
                )
            )
        super().__init__(placeholder=_("Pick your side and role"), min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(_("This only works in a server."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        side_key, lane = self.values[0].split(":", 1)
        ok, message = await self.cog.apply_join(
            interaction.guild, self.scrim_id, interaction.user, side_key, lane
        )
        await interaction.followup.send(message, ephemeral=True)


class SlotView(discord.ui.View):
    """Vista efímera que envuelve el selector de lado y rol."""

    def __init__(self, cog: "ScrimsLoL", scrim_id: int, slots: List[Tuple[str, str]]) -> None:
        super().__init__(timeout=180.0)
        self.add_item(SlotSelect(cog, scrim_id, slots))


class ScrimView(discord.ui.View):
    """Botones persistentes de un post de scrim."""

    def __init__(self, cog: "ScrimsLoL") -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.join_button.label = _("Join")
        self.leave_button.label = _("Leave")
        self.accept_button.label = _("Accept as team")
        self.close_button.label = _("Close")
        self.cancel_button.label = _("Cancel")

    async def _scrim(self, interaction: discord.Interaction) -> Optional[dict]:
        if interaction.guild is None:
            await interaction.response.send_message(_("This only works in a server."), ephemeral=True)
            return None
        scrim = await self.cog.scrim_by_message(interaction.guild, interaction.message.id)
        if scrim is None:
            await interaction.response.send_message(_("This scrim no longer exists."), ephemeral=True)
            return None
        return scrim

    @discord.ui.button(label="Join", emoji="🙋", style=discord.ButtonStyle.success, custom_id="scrims:join")
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        scrim = await self._scrim(interaction)
        if scrim is None:
            return
        slots = joinable_slots(scrim)
        if not slots:
            await interaction.response.send_message(_("The scrim is full."), ephemeral=True)
            return
        await interaction.response.send_message(view=SlotView(self.cog, scrim["id"], slots), ephemeral=True)

    @discord.ui.button(label="Leave", emoji="🚪", style=discord.ButtonStyle.secondary, custom_id="scrims:leave")
    async def leave_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        scrim = await self._scrim(interaction)
        if scrim is None:
            return
        await interaction.response.defer(ephemeral=True)
        ok, message = await self.cog.apply_leave(interaction.guild, scrim["id"], interaction.user)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Accept as team", emoji="🛡️", style=discord.ButtonStyle.primary, custom_id="scrims:accept")
    async def accept_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        scrim = await self._scrim(interaction)
        if scrim is None:
            return
        await interaction.response.defer(ephemeral=True)
        ok, message = await self.cog.apply_accept(interaction.guild, scrim["id"], interaction.user)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Close", emoji="🏁", style=discord.ButtonStyle.primary, custom_id="scrims:close")
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        scrim = await self._scrim(interaction)
        if scrim is None:
            return
        if not await self.cog.can_manage(interaction.guild, interaction.user, scrim):
            await interaction.response.send_message(
                _("Only the participants or the staff can close this scrim."), ephemeral=True
            )
            return
        await interaction.response.send_modal(ScoreModal(self.cog, scrim["id"]))

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.danger, custom_id="scrims:cancel")
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        scrim = await self._scrim(interaction)
        if scrim is None:
            return
        await interaction.response.defer(ephemeral=True)
        ok, message = await self.cog.apply_cancel(interaction.guild, scrim["id"], interaction.user)
        await interaction.followup.send(message, ephemeral=True)


class NanReviewView(discord.ui.View):
    def __init__(self, cog, job_id, user_id, can_propose=True, has_candidates=False):
        super().__init__(timeout=300)
        self.cog, self.job_id, self.user_id = cog, job_id, user_id
        self.propose.label = _("Propose recognized winner")
        self.propose.disabled = not can_propose
        self.stats.label = _("Save identified statistics")
        self.identity.label = _("Manage Riot IDs")
        self.reject.label = _("These names are not mine")
        self.reject.disabled = not has_candidates

    @discord.ui.button(label="Propose recognized winner", style=discord.ButtonStyle.primary)
    async def propose(self, interaction, button):
        if interaction.user.id != self.user_id or not self.cog._identity_active:
            await interaction.response.send_message(_("This review belongs to another player."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            warning = await self.cog._nan_propose_in_thread(interaction.guild, interaction.channel, interaction.user.id, self.job_id)
            await interaction.followup.send(warning or _("Result proposed; awaiting the opposing side."), ephemeral=True)
            self.stop()
        except (ValueError, sqlite3.Error):
            await interaction.followup.send(_("The recognition is unavailable, ambiguous or outdated."), ephemeral=True)

    @discord.ui.button(label="Save identified statistics", style=discord.ButtonStyle.secondary)
    async def stats(self, interaction, button):
        if interaction.user.id != self.user_id or not self.cog._identity_active:
            await interaction.response.send_message(_("This review belongs to another player."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            count = await self.cog._nan_apply_stats_in_thread(interaction.guild, interaction.channel, interaction.user.id, self.job_id)
            await interaction.followup.send(_("Saved statistics for {count} players.").format(count=count), ephemeral=True)
        except (ValueError, sqlite3.Error):
            await interaction.followup.send(_("The recognition is unavailable, ambiguous or outdated."), ephemeral=True)

    @discord.ui.button(label="Manage Riot IDs", style=discord.ButtonStyle.secondary)
    async def identity(self, interaction, button):
        if interaction.user.id != self.user_id or not self.cog._identity_active:
            await interaction.response.send_message(_("This review belongs to another player."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        profile = await self.cog._identity_call(self.cog.identity.list_profile, interaction.guild.id, interaction.user.id)
        view = IdentityPanel(self.cog.identity, interaction.guild.id, interaction.user.id, profile, views=self.cog._identity_views, is_active=lambda: self.cog._identity_active, call=self.cog._identity_call)
        await interaction.followup.send(embed=profile_embed(profile), view=view, ephemeral=True)

    @discord.ui.button(label="These names are not mine", style=discord.ButtonStyle.secondary)
    async def reject(self, interaction, button):
        if interaction.user.id != self.user_id or not self.cog._identity_active:
            await interaction.response.send_message(_("This review belongs to another player."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            count = await self.cog._identity_call(self.cog.nan_store.reject_candidates, interaction.guild.id, self.job_id, interaction.user.id)
            self.reject.disabled = True
            try:
                await interaction.message.edit(view=self)
            except discord.HTTPException:
                log.warning("Could not disable recognition rejection control")
            await interaction.followup.send(_("Rejected {count} possible identity matches.").format(count=count), ephemeral=True)
        except (ValueError, sqlite3.Error):
            await interaction.followup.send(_("The recognition is unavailable, ambiguous or outdated."), ephemeral=True)


@cog_i18n(_)
class ScrimsLoL(InhouseIntegration, DashboardIntegration, commands.Cog):
    """Scrims, Inhouses, colas, MMR, clasificaciones y drafts opcionales de League of Legends."""

    __author__ = "Killerbite95"
    __version__ = "0.4.0"

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x5C21A0B1, force_registration=True)
        self.config.register_guild(
            teams={},
            next_team_id=1,
            scrims={},
            next_scrim_id=1,
            timezone="Europe/Madrid",
            training_continuation_seconds=900,
        )
        self._locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._board_locks: Dict[Tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)
        self._view: Optional[discord.ui.View] = None
        self._identity_views = weakref.WeakSet()
        self._identity_active = False
        self.identity = IdentityStore(cog_data_path(self) / "identities.sqlite3")
        self.moderation = ModerationStore(cog_data_path(self) / "identities.sqlite3", QueueStore._cancel_reservation)
        self.training = TrainingStore(cog_data_path(self) / "identities.sqlite3", self.moderation)
        self.ratings = RatingStore(cog_data_path(self) / "identities.sqlite3", RatingRules, rate_match)
        self.matches = MatchStore(cog_data_path(self) / "identities.sqlite3", self.ratings)
        self.queues = QueueStore(cog_data_path(self) / "identities.sqlite3", MatchStore.create_inhouse_in_transaction, self.ratings, self.moderation)
        self.arencup_store = ArenCupStore(cog_data_path(self) / "identities.sqlite3")
        self.nan_store = NanStore(cog_data_path(self) / "identities.sqlite3")
        self.nan_client = NanClient(nan_token_provider(bot))
        self.nan_processor = NanProcessor(self.nan_store, self.nan_client, nan_consensus, NanError, identity_matcher=nan_match_observation, sanitizer=nan_sanitize)
        self._nan_task = None
        self.arencup_client = ArenCupClient(red_token_provider(bot))
        self.arencup = ArenCupCoordinator(self.arencup_store, self.arencup_client)
        self._arencup_task = None
        self._inhouse_locks = defaultdict(asyncio.Lock)
        self._inhouse_lobby_locks = defaultdict(asyncio.Lock)
        self._inhouse_ready_locks = defaultdict(asyncio.Lock)
        self._inhouse_board_locks = defaultdict(asyncio.Lock)
        self._inhouse_result_locks = defaultdict(asyncio.Lock)
        self._training_views = []
        self.position_icons = PositionIcons()
        self._position_icons_task = None
        self._identity_call = IdentityService().call

    async def cog_load(self) -> None:
        await self._identity_call(self.identity.initialize)
        await self._identity_call(self.training.initialize)
        await self._identity_call(self.queues.initialize)
        await self._identity_call(self.ratings.initialize)
        await self._identity_call(self.moderation.initialize)
        await self._identity_call(self.arencup_store.initialize)
        await self._identity_call(self.nan_store.initialize)
        await self._identity_call(self.nan_store.recover_running)
        await super().cog_load()
        await self._migrate_signups()
        await self._sweep_all()
        self._view = ScrimView(self)
        self.bot.add_view(self._view)
        self._training_views = [TrainingPostView(self), EncounterView(self), ResultDecisionView(self), QueueView(self), DuoInviteView(self), ReadyView(self), InhouseLobbyView(self), RankingView(self)]
        for view in self._training_views:
            self.bot.add_view(view)
        for guild in self.bot.guilds:
            try:
                await self._refresh_inhouse_boards(guild)
            except (sqlite3.Error, discord.HTTPException):
                log.warning("Could not recover leaderboard messages for guild %s", guild.id)
        self._identity_active = True
        self._position_icons_task = asyncio.create_task(self._load_position_icons())
        if not self.expire_loop.is_running():
            self.expire_loop.start()

    def cog_unload(self) -> None:
        self._identity_active = False
        if self._position_icons_task is not None:
            self._position_icons_task.cancel()
        if self._arencup_task is not None:
            self._arencup_task.cancel()
        if self._nan_task is not None:
            self._nan_task.cancel()
        self.expire_loop.cancel()
        for view in self._training_views:
            view.stop()
        self._training_views.clear()
        for view in list(self._identity_views):
            view.stop()
        self._identity_views.clear()
        if self._view is not None:
            self._view.stop()
            self._view = None

    def format_help_for_context(self, ctx: commands.Context) -> str:
        pre = super().format_help_for_context(ctx)
        return _("{pre}\n\nVersion: {version}").format(pre=pre, version=self.__version__)

    async def _load_position_icons(self):
        try:
            await self.bot.wait_until_ready()
            while True:
                await self.position_icons.refresh(self.bot)
                await asyncio.sleep(600)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Could not load application position emojis; using Unicode")

    def position_icon(self, lane):
        return self.position_icons.get(lane)

    def _delete_local_user(self, user_id: int):
        # Keep the service lock for the entire local deletion sequence.
        affected = self.ratings.affected_user_messages(user_id)
        queue_refs = self.queues.user_references(user_id)
        self.arencup_store.delete_user(user_id)
        self.nan_store.delete_user(user_id)
        self.identity.delete_user(user_id)
        self.ratings.delete_user(user_id)
        self.training.delete_user(user_id)
        self.queues.delete_user(user_id)
        self.moderation.delete_user(user_id)
        return affected, queue_refs

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        self._invalidate_identity_views(user_id)
        affected, queue_refs = await self._identity_call(self._delete_local_user, user_id)
        for ref in queue_refs["queues"]:
            guild = self.bot.get_guild(ref["guild_id"])
            if guild:
                try:
                    await self._refresh_inhouse_queue(guild, ref["queue_id"])
                except (sqlite3.Error, discord.HTTPException):
                    log.exception("Could not remove deleted user from a queue message")
        for ref in queue_refs["reservations"]:
            guild = self.bot.get_guild(ref["guild_id"])
            if guild:
                await self._inhouse_redact_reservation(guild, ref)
        for result in affected:
            guild = self.bot.get_guild(result["guild_id"])
            if guild:
                try:
                    await self._inhouse_refresh_corrected_result(guild, result["game_id"])
                except (sqlite3.Error, discord.HTTPException):
                    log.exception("Could not remove deleted user from a result message")
        for guild in self.bot.guilds:
            try:
                await self._refresh_inhouse_boards(guild)
            except (sqlite3.Error, discord.HTTPException):
                log.exception("Could not refresh a leaderboard after user deletion")
        uid = str(user_id)
        for guild_id in await self.config.all_guilds():
            async with self._locks[guild_id]:
                guild_conf = self.config.guild_from_id(guild_id)
                async with guild_conf.teams() as teams:
                    for team_id in list(teams):
                        team = teams[team_id]
                        for entry in team.get("management_log", []):
                            if entry.get("actor_id") == user_id:
                                entry["actor_id"] = 0
                            if entry.get("subject_id") == user_id:
                                entry["subject_id"] = 0
                        members = team.get("members", {})
                        if uid not in members:
                            continue
                        if team.get("captain_id") == user_id:
                            remaining = [member for member in members if member != uid]
                            if not remaining:
                                del teams[team_id]
                                continue
                            team["captain_id"] = int(remaining[0])
                            members[remaining[0]] = "captain"
                        members.pop(uid, None)
                async with guild_conf.scrims() as scrims:
                    for scrim_id in list(scrims):
                        scrim = scrims[scrim_id]
                        if scrim.get("author_id") == user_id:
                            scrim["author_id"] = 0
                        for side_key in ("side", "rival"):
                            side = scrim.get(side_key)
                            if not side:
                                continue
                            side["signups"] = {lane: uid for lane, uid in _signups_of(side).items() if uid != user_id}

    def _invalidate_identity_views(self, user_id: int, guild_id: Optional[int] = None) -> None:
        for view in list(self._identity_views):
            owner = getattr(view, "parent", view)
            if getattr(owner, "user_id", None) == user_id and (guild_id is None or getattr(owner, "guild_id", None) == guild_id):
                owner.invalidated = True
                view.stop()

    # ------------------------------------------------------------------ helpers

    async def _reply(
        self,
        ctx: commands.Context,
        content: Optional[str] = None,
        *,
        embed: Optional[discord.Embed] = None,
        view: Optional[discord.ui.View] = None,
        keep: bool = False,
    ) -> Optional[discord.Message]:
        """Responde en privado: efimero en slash, autoborrado en prefijo."""
        if ctx.interaction is not None:
            kwargs = {"ephemeral": True}
            if content is not None:
                kwargs["content"] = content
            if embed is not None:
                kwargs["embed"] = embed
            view_types = tuple(cls for cls in (getattr(discord.ui, "View", None), getattr(discord.ui, "LayoutView", None)) if isinstance(cls, type))
            if view_types and isinstance(view, view_types):
                kwargs["view"] = view
            if ctx.interaction.response.is_done():
                return await ctx.interaction.followup.send(**kwargs)
            return await ctx.send(**kwargs)
        return await ctx.send(
            content,
            embed=embed,
            view=view,
            delete_after=None if keep else PRIVATE_DELETE_AFTER,
        )

    async def _require_guild(self, ctx: commands.Context) -> Optional[discord.Guild]:
        if ctx.guild is None:
            await self._reply(ctx, _("This command only works in a server."))
            return None
        return ctx.guild

    @staticmethod
    def _find_by_user(teams: Dict[str, dict], user_id: int) -> Optional[Tuple[str, dict]]:
        uid = str(user_id)
        for team_id, team in teams.items():
            if uid in team.get("members", {}):
                return team_id, team
        return None

    @staticmethod
    def _find_by_name(teams: Dict[str, dict], name: str) -> Optional[Tuple[str, dict]]:
        wanted = name.casefold()
        for team_id, team in teams.items():
            if str(team.get("name", "")).casefold() == wanted:
                return team_id, team
        return None

    @staticmethod
    def _find_by_tag(teams: Dict[str, dict], tag: str) -> Optional[Tuple[str, dict]]:
        wanted = tag.casefold()
        for team_id, team in teams.items():
            if str(team.get("tag", "")).casefold() == wanted:
                return team_id, team
        return None

    def _team_card(self, ctx: commands.Context, guild: discord.Guild, team: dict) -> discord.Embed:
        name = team.get("name", "?")
        tag = team.get("tag") or ""
        title = _("🛡️ {name} · [{tag}]").format(name=name, tag=tag) if tag else _("🛡️ {name}").format(name=name)
        embed = discord.Embed(title=title, colour=COLOR_TEAM)

        members = team.get("members", {})
        starters = [uid for uid, role in members.items() if role != "sub"]
        subs = [uid for uid, role in members.items() if role == "sub"]

        captain_id = str(team.get("captain_id", ""))
        embed.add_field(
            name=_("🎯 Starters ({count}/{total})").format(count=len(starters), total=STARTER_SLOTS),
            value=f"{_bar(len(starters))}\n{_member_lines(guild, starters, captain_id)}",
            inline=False,
        )
        embed.add_field(
            name=_("🪑 Subs ({count})").format(count=len(subs)),
            value=_member_lines(guild, subs),
            inline=False,
        )
        if tag:
            embed.add_field(name=_("🏷️ Tag"), value=f"`{tag}`", inline=True)

        embed.set_footer(text=_("Scrims LoL · Team #{id}").format(id=team.get("id", "?")))
        created = team.get("created_at")
        if created:
            embed.timestamp = datetime.datetime.fromtimestamp(int(created), tz=datetime.timezone.utc)
        if ctx.bot.user is not None:
            embed.set_author(name=_("Scrims LoL"), icon_url=ctx.bot.user.display_avatar.url)
        return embed

    async def _captain_team(self, ctx: commands.Context, guild: discord.Guild) -> Optional[Tuple[str, dict]]:
        teams = await self.config.guild(guild).teams()
        found = self._find_by_user(teams, ctx.author.id)
        if found is None:
            await self._reply(
                ctx, _("You do not belong to any team. Create one with `{cmd}`.").format(cmd=_command_path(ctx, "create"))
            )
            return None
        if found[1].get("captain_id") != ctx.author.id:
            await self._reply(ctx, _("Only the captain can do this."))
            return None
        return found

    async def scrim_by_message(self, guild: discord.Guild, message_id: int) -> Optional[dict]:
        scrims = await self.config.guild(guild).scrims()
        for scrim in scrims.values():
            if scrim.get("message_id") == message_id:
                return scrim
        return None

    async def _get_scrim(self, guild: discord.Guild, scrim_id: int) -> Optional[dict]:
        scrims = await self.config.guild(guild).scrims()
        return scrims.get(str(scrim_id))

    async def _migrate_signups(self) -> None:
        """Convierte los apuntados guardados como lista al formato por rol."""
        for guild in self.bot.guilds:
            scrims = await self.config.guild(guild).scrims()
            changed = False
            for scrim in scrims.values():
                for key in ("side", "rival"):
                    side = scrim.get(key)
                    if not side:
                        continue
                    raw = side.get("signups")
                    if isinstance(raw, list):
                        side["signups"] = {lane: int(uid) for lane, uid in zip(LANE_ROLES, raw)}
                        changed = True
            if changed:
                await self.config.guild(guild).scrims.set(scrims)

    async def _side_user_ids(self, guild: discord.Guild, side: Optional[dict]) -> List[int]:
        if not side:
            return []
        if side.get("kind") == "team" and side.get("team_id"):
            teams = await self.config.guild(guild).teams()
            team = teams.get(str(side["team_id"]))
            if team:
                return [int(uid) for uid in team.get("members", {})]
        return list(_signups_of(side).values())

    async def can_manage(self, guild: discord.Guild, user: discord.abc.User, scrim: dict) -> bool:
        if user.id == scrim.get("author_id"):
            return True
        member = guild.get_member(user.id)
        if member is not None:
            if member.guild_permissions.manage_guild or await self.bot.is_mod(member):
                return True
        teams = await self.config.guild(guild).teams()
        for side_key in ("side", "rival"):
            side = scrim.get(side_key) or {}
            if user.id in _signups_of(side).values():
                return True
            team_id = side.get("team_id")
            if team_id and str(team_id) in teams and str(user.id) in teams[str(team_id)].get("members", {}):
                return True
        return False

    # ------------------------------------------------------------------- board

    def _side_value(self, guild: discord.Guild, side: Optional[dict]) -> str:
        if not side:
            return "—"
        if side.get("kind") == "team":
            return _("🛡️ **{name}**").format(name=side.get("label", "?"))
        signups = _signups_of(side)
        lines = [
            "{bar} {count}/{total}".format(
                bar=_bar(len(signups), STARTER_SLOTS), count=len(signups), total=STARTER_SLOTS
            )
        ]
        for lane in LANE_ROLES:
            uid = signups.get(lane)
            if uid is None:
                who = "—"
            else:
                member = guild.get_member(uid)
                who = member.mention if member else f"<@{uid}>"
            lines.append("{emoji} {label} · {who}".format(emoji=self.position_icon(lane), label=_lane_label(lane), who=who))
        return "\n".join(lines)

    def _scrim_embed(self, guild: discord.Guild, scrim: dict) -> discord.Embed:
        status = scrim.get("status", "open")
        title = _("🎯 Legacy Scrim L-{id} · {side}").format(id=scrim.get("id", "?"), side=scrim.get("side", {}).get("label", "?"))
        embed = discord.Embed(title=title, colour=STATUS_COLORS.get(status, COLOR_TEAM))

        embed.add_field(name=_("Status"), value=_status_label(status), inline=True)
        embed.add_field(name=_("Looking for"), value=_side_kind_label(scrim.get("looks_for", "team")), inline=True)
        embed.add_field(name=_("Format"), value=self._format_text(scrim), inline=True)

        embed.add_field(name=_("My side"), value=self._side_value(guild, scrim.get("side")), inline=False)
        rival_side = scrim.get("rival")
        if rival_side:
            rival_value = self._side_value(guild, rival_side)
        elif scrim.get("looks_for") == "team":
            rival_value = _("Not claimed yet.")
        else:
            rival_value = self._side_value(guild, {"kind": scrim.get("looks_for"), "signups": {}})
        embed.add_field(name=_("Opponent"), value=rival_value, inline=False)

        start = int(scrim.get("start", 0))
        embed.add_field(
            name=_("Start"),
            value=_("{time} ({relative})").format(time=_fmt_when(start), relative=_fmt_relative(start)),
            inline=False,
        )

        rank = self._rank_text(scrim)
        if rank:
            embed.add_field(name=_("Rank"), value=rank, inline=True)
        if scrim.get("contact"):
            embed.add_field(name=_("Contact"), value=str(scrim["contact"]), inline=True)

        if scrim.get("score"):
            score = scrim["score"]
            embed.add_field(
                name=_("Score"),
                value=_("{us} - {them}").format(us=score.get("us", 0), them=score.get("them", 0)),
                inline=False,
            )
        if scrim.get("photos"):
            embed.add_field(name=_("Photos"), value=str(len(scrim["photos"])), inline=True)

        embed.set_footer(text=_("Scrims LoL · #{id}").format(id=scrim.get("id", "?")))
        author = guild.get_member(int(scrim.get("author_id") or 0))
        if author is not None:
            embed.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        created = scrim.get("created_at")
        if created:
            embed.timestamp = datetime.datetime.fromtimestamp(int(created), tz=datetime.timezone.utc)
        return embed

    @staticmethod
    def _format_text(scrim: dict) -> str:
        text = "BO{bo}".format(bo=scrim.get("bo", 1))
        if scrim.get("fearless"):
            text = "{text} · Fearless".format(text=text)
        return text

    @staticmethod
    def _rank_text(scrim: dict) -> str:
        low = scrim.get("tier_min") or ""
        high = scrim.get("tier_max") or ""
        if low and high:
            return "{low} – {high}".format(low=low, high=high)
        return low or high or ""

    @staticmethod
    def _my_side_full(scrim: dict) -> bool:
        side = scrim.get("side") or {}
        if side.get("kind") == "team":
            return True
        return len(_signups_of(side)) >= STARTER_SLOTS

    @staticmethod
    def _rival_full(scrim: dict) -> bool:
        if scrim.get("looks_for") == "team":
            return (scrim.get("rival") or {}).get("kind") == "team"
        return len(_signups_of(scrim.get("rival"))) >= STARTER_SLOTS

    def _board_view(self, scrim: dict) -> Optional[discord.ui.View]:
        status = scrim.get("status")
        if status in ("closed", "cancelled", "expired"):
            return None
        view = ScrimView(self)
        if status != "open":
            # Emparejada: solo quedan Cerrar y Cancelar.
            view.remove_item(view.join_button)
            view.remove_item(view.leave_button)
            view.remove_item(view.accept_button)
            return view
        if scrim.get("looks_for") == "team":
            view.remove_item(view.join_button)
            view.remove_item(view.leave_button)
        else:
            view.remove_item(view.accept_button)
        return view

    async def _refresh_board(self, guild: discord.Guild, scrim: dict) -> None:
        async with self._board_locks[(guild.id, int(scrim["id"]))]:
            scrim = await self._get_scrim(guild, scrim["id"])
            if scrim is None:
                return
            channel = guild.get_channel(int(scrim.get("channel_id") or 0))
            if channel is None or not scrim.get("message_id"):
                return
            try:
                message = await channel.fetch_message(int(scrim["message_id"]))
                await message.edit(embed=self._scrim_embed(guild, scrim), view=self._board_view(scrim))
            except (discord.HTTPException, ValueError):
                log.warning("Could not refresh scrim %s in guild %s", scrim.get("id"), guild.id)

    async def _attach_thread(self, guild: discord.Guild, scrim: dict) -> bool:
        thread_id = await self._open_thread(guild, scrim)
        if not thread_id:
            return False
        attached = False
        async with self._locks[guild.id]:
            scrims = await self.config.guild(guild).scrims()
            current = scrims.get(str(scrim["id"]))
            if current and current.get("status") == "matched" and not current.get("thread_id"):
                current["thread_id"] = thread_id
                await self.config.guild(guild).scrims.set(scrims)
                attached = True
        if not attached:
            await self._archive_thread(guild, {"thread_id": thread_id})
        return attached

    async def _open_thread(self, guild: discord.Guild, scrim: dict) -> Optional[int]:
        channel = guild.get_channel(int(scrim.get("channel_id") or 0))
        if channel is None:
            return None
        rival = scrim.get("rival") or {}
        name = "Scrim #{id}: {mine} vs {theirs}".format(
            id=scrim.get("id", "?"),
            mine=scrim.get("side", {}).get("label", "?"),
            theirs=rival.get("label", "?"),
        )
        try:
            thread = await channel.create_thread(
                name=name[:90],
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=1440,
            )
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not create private thread for scrim %s", scrim.get("id"))
            return None

        users: List[int] = []
        users.extend(await self._side_user_ids(guild, scrim.get("side")))
        users.extend(await self._side_user_ids(guild, rival))
        for uid in dict.fromkeys(users):
            member = guild.get_member(uid)
            if member is None:
                continue
            try:
                await thread.add_user(member)
            except discord.DiscordException:
                pass

        try:
            await thread.send(embed=self._thread_embed(guild, scrim))
        except discord.HTTPException:
            pass
        return thread.id

    def _thread_embed(self, guild: discord.Guild, scrim: dict) -> discord.Embed:
        embed = discord.Embed(
            title=_("Scrim #{id} matched").format(id=scrim.get("id", "?")),
            colour=COLOR_MATCHED,
            description=_("This private thread is for both sides to agree on the details."),
        )
        embed.add_field(name=_("My side"), value=self._side_value(guild, scrim.get("side")), inline=False)
        embed.add_field(name=_("Opponent"), value=self._side_value(guild, scrim.get("rival")), inline=False)
        start = int(scrim.get("start", 0))
        embed.add_field(name=_("Start"), value=_fmt_when(start), inline=False)
        embed.add_field(name=_("Format"), value=self._format_text(scrim), inline=True)
        if scrim.get("contact"):
            embed.add_field(name=_("Contact"), value=str(scrim["contact"]), inline=True)
        return embed

    # ---------------------------------------------------------------- mutations

    async def _legacy_has_suspended(self, guild, scrim):
        players = {scrim.get("author_id")}
        teams = await self.config.guild(guild).teams()
        for side_key in ("side", "rival"):
            side = scrim.get(side_key) or {}
            players.update(_signups_of(side).values())
            team = teams.get(str(side.get("team_id")))
            if team:
                players.update(int(uid) for uid, role in team.get("members", {}).items() if role in ("player", "captain"))
        return await self._identity_call(self.moderation.any_blocked, guild.id, players)

    async def apply_join(
        self,
        guild: discord.Guild,
        scrim_id: int,
        user: discord.abc.User,
        side_key: str,
        role: str,
    ) -> Tuple[bool, str]:
        async with self._locks[guild.id]:
            if await self._identity_call(self.moderation.is_blocked, guild.id, user.id):
                return False, _("Participation is temporarily suspended")
            scrims = await self.config.guild(guild).scrims()
            scrim = scrims.get(str(scrim_id))
            if scrim is None:
                return False, _("That scrim does not exist.")
            if scrim.get("status") != "open":
                return False, _("That scrim is not open.")
            if user.id == scrim.get("author_id"):
                return False, _("You are already signed up.")
            if side_key not in ("side", "rival") or role not in LANE_ROLES:
                return False, _("Pick your side and role")

            if user.id in _signups_of(scrim.get("side")).values() or user.id in _signups_of(
                scrim.get("rival")
            ).values():
                return False, _("You are already signed up.")

            side = scrim.get(side_key) or {}
            if side_key == "side" and side.get("kind") not in ("mix", "open"):
                return False, _("This side is not open.")
            if side_key == "rival" and scrim.get("looks_for") not in ("mix", "open"):
                return False, _("This side is not open.")

            signups = _signups_of(side)
            if role in signups:
                return False, _("That role is already taken.")

            signups[role] = user.id
            side["signups"] = signups
            if side_key == "rival":
                side["kind"] = scrim.get("looks_for")
                side["label"] = _side_kind_label(scrim.get("looks_for", "mix"))
            scrim[side_key] = side

            if self._my_side_full(scrim) and self._rival_full(scrim):
                if await self._legacy_has_suspended(guild, scrim):
                    return False, _("A lineup contains a suspended player")
                scrim["status"] = "matched"
            await self.config.guild(guild).scrims.set(scrims)

        if scrim.get("status") == "matched":
            await self._attach_thread(guild, scrim)
        await self._refresh_board(guild, scrim)
        if scrim.get("status") == "matched":
            return True, _("✅ You joined and the scrim is complete.")
        return True, _("✅ You joined the scrim.")

    async def apply_leave(self, guild: discord.Guild, scrim_id: int, user: discord.abc.User) -> Tuple[bool, str]:
        async with self._locks[guild.id]:
            scrims = await self.config.guild(guild).scrims()
            scrim = scrims.get(str(scrim_id))
            if scrim is None:
                return False, _("That scrim does not exist.")
            if scrim.get("status") != "open":
                return False, _("That scrim is not open.")
            if user.id == scrim.get("author_id"):
                return False, _("You cannot leave your own scrim.")

            side = scrim.get("side") or {}
            rival = scrim.get("rival") or {}
            my_signups = _signups_of(side)
            rival_signups = _signups_of(rival)

            if user.id in my_signups.values():
                side["signups"] = {ln: uid for ln, uid in my_signups.items() if uid != user.id}
                scrim["side"] = side
            elif user.id in rival_signups.values():
                rival["signups"] = {ln: uid for ln, uid in rival_signups.items() if uid != user.id}
                scrim["rival"] = rival
            else:
                return False, _("You are not signed up.")
            await self.config.guild(guild).scrims.set(scrims)
        await self._refresh_board(guild, scrim)
        return True, _("✅ You left the scrim.")

    async def apply_accept(self, guild: discord.Guild, scrim_id: int, user: discord.abc.User) -> Tuple[bool, str]:
        async with self._locks[guild.id]:
            if await self._identity_call(self.moderation.is_blocked, guild.id, user.id):
                return False, _("Participation is temporarily suspended")
            scrims = await self.config.guild(guild).scrims()
            scrim = scrims.get(str(scrim_id))
            if scrim is None:
                return False, _("That scrim does not exist.")
            if scrim.get("status") != "open":
                return False, _("That scrim is not open.")
            if scrim.get("looks_for") != "team":
                return False, _("This scrim is not looking for a team.")
            if scrim.get("rival"):
                return False, _("This scrim already has a rival.")
            teams = await self.config.guild(guild).teams()
            found = self._find_by_user(teams, user.id)
            if found is None:
                return False, _("You do not belong to any team.")
            team_id, team = found
            if team.get("captain_id") != user.id:
                return False, _("Only the captain can accept a scrim.")
            if scrim.get("side", {}).get("team_id") == int(team_id):
                return False, _("You cannot accept your own scrim.")
            scrim["rival"] = {
                "kind": "team",
                "team_id": int(team_id),
                "label": team.get("name", "?"),
                "signups": {},
            }
            if self._my_side_full(scrim) and self._rival_full(scrim):
                if await self._legacy_has_suspended(guild, scrim):
                    return False, _("A lineup contains a suspended player")
                scrim["status"] = "matched"
            await self.config.guild(guild).scrims.set(scrims)

        if scrim.get("status") == "matched":
            thread_attached = await self._attach_thread(guild, scrim)
        await self._refresh_board(guild, scrim)
        if scrim.get("status") == "matched":
            if thread_attached:
                return True, _("✅ Scrim matched. A private thread was created.")
            return True, _("✅ Scrim matched, but I could not create a private thread. Please contact the staff.")
        return True, _("✅ Team accepted. Waiting for your side to be complete.")

    async def apply_cancel(self, guild: discord.Guild, scrim_id: int, user: discord.abc.User) -> Tuple[bool, str]:
        scrim = await self._get_scrim(guild, scrim_id)
        if scrim is None:
            return False, _("That scrim does not exist.")
        async with self._locks[guild.id]:
            scrims = await self.config.guild(guild).scrims()
            current = scrims.get(str(scrim_id))
            if current is None:
                return False, _("That scrim does not exist.")
            if not await self.can_manage(guild, user, current):
                return False, _("Only the participants or the staff can cancel this scrim.")
            if current.get("status") in ("closed", "cancelled", "expired"):
                return False, _("That scrim is already finished.")
            current["status"] = "cancelled"
            await self.config.guild(guild).scrims.set(scrims)
        await self._refresh_board(guild, current)
        return True, _("✅ Scrim cancelled.")

    async def apply_close(
        self, guild: discord.Guild, scrim_id: int, score: str, user: discord.abc.User
    ) -> Tuple[bool, str]:
        try:
            us, them = _parse_score(score)
        except ValueError:
            return False, _("The score must look like `2-1`.")
        scrim = await self._get_scrim(guild, scrim_id)
        if scrim is None:
            return False, _("That scrim does not exist.")
        async with self._locks[guild.id]:
            scrims = await self.config.guild(guild).scrims()
            current = scrims.get(str(scrim_id))
            if current is None:
                return False, _("That scrim does not exist.")
            if not await self.can_manage(guild, user, current):
                return False, _("Only the participants or the staff can close this scrim.")
            if current.get("status") in ("closed", "cancelled", "expired"):
                return False, _("That scrim is already finished.")
            if current.get("status") != "matched":
                return False, _("The scrim has no opponent yet.")
            current["score"] = {"us": us, "them": them}
            current["status"] = "closed"
            await self.config.guild(guild).scrims.set(scrims)
        await self._refresh_board(guild, current)
        await self._archive_thread(guild, current)
        return True, _("✅ Scrim closed with {us}-{them}.").format(us=us, them=them)

    async def _archive_thread(self, guild: discord.Guild, scrim: dict) -> None:
        thread_id = scrim.get("thread_id")
        if not thread_id:
            return
        thread = guild.get_thread(int(thread_id))
        if thread is None:
            return
        try:
            await thread.edit(archived=True)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------- loops

    async def _sweep_scrims(self, guild: discord.Guild) -> bool:
        """Caduca las scrims vencidas de un servidor y devuelve si cambió algo."""
        now = int(time.time())
        expired = []
        async with self._locks[guild.id]:
            scrims = await self.config.guild(guild).scrims()
            for scrim in scrims.values():
                status = scrim.get("status")
                start = int(scrim.get("start", 0))
                if (status == "open" and now >= start) or (
                    status == "matched" and now >= start + GRACE_SECONDS
                ):
                    scrim["status"] = "expired"
                    expired.append(scrim)
            if expired:
                await self.config.guild(guild).scrims.set(scrims)
        for scrim in expired:
            await self._refresh_board(guild, scrim)
        return bool(expired)

    async def _sweep_all(self) -> None:
        try:
            expired_ready = await self._identity_call(self.queues.expire)
            for entry in expired_ready:
                guild = self.bot.get_guild(entry["guild_id"])
                if guild:
                    channel = guild.get_channel(entry["notice_channel_id"]) if entry["notice_channel_id"] else None
                    if channel and entry["notice_message_id"]:
                        try:
                            message = await channel.fetch_message(entry["notice_message_id"])
                            await message.edit(view=None)
                        except discord.HTTPException:
                            log.warning("Could not disable expired ready check %s", entry["id"])
                    await self._refresh_inhouse_queue(guild, entry["queue_id"])
                    await self._inhouse_try_reserve(guild, entry["queue_id"])
            for entry in await self._identity_call(self.queues.queues_ready_to_match):
                guild = self.bot.get_guild(entry["guild_id"])
                if guild:
                    try:
                        await self._inhouse_try_reserve(guild, entry["id"])
                    except (QueueError, sqlite3.Error, discord.HTTPException):
                        log.exception("Could not recover queue %s", entry["id"])
            pending_ready = await self._identity_call(self.queues.pending)
            for entry in pending_ready:
                if entry["notice_message_id"]:
                    guild = self.bot.get_guild(entry["guild_id"])
                    channel = guild.get_channel(entry["notice_channel_id"]) if guild and entry["notice_channel_id"] else None
                    if channel:
                        try:
                            await channel.fetch_message(entry["notice_message_id"])
                        except discord.NotFound:
                            await self._identity_call(self.queues.clear_missing_notice, entry["guild_id"], entry["id"], entry["notice_message_id"])
                            entry["notice_message_id"] = None
                        except discord.HTTPException:
                            log.warning("Could not check ready notice %s", entry["id"])
                if not entry["notice_message_id"]:
                    guild = self.bot.get_guild(entry["guild_id"])
                    if guild:
                        try:
                            await self._inhouse_publish_ready(guild, entry["id"])
                        except (QueueError, sqlite3.Error, discord.HTTPException):
                            log.warning("Could not recover ready check %s", entry["id"])
        except Exception:
            log.exception("Inhouse recovery failed")
        try:
            _, _, _, expired = await self._identity_call(self.training.expire)
            for entry in expired:
                guild = self.bot.get_guild(entry["guild_id"])
                channel = (guild.get_channel(entry["channel_id"]) or guild.get_thread(entry["channel_id"])) if guild and entry["channel_id"] else None
                if channel and entry["message_id"]:
                    try:
                        message = await channel.fetch_message(entry["message_id"])
                        await message.edit(view=None)
                    except discord.HTTPException:
                        log.warning("Could not disable expired training controls %s", entry["message_id"])
        except Exception:
            log.exception("Training expiration failed")
        for guild in self.bot.guilds:
            try:
                if await self.bot.cog_disabled_in_guild(self, guild):
                    continue
                await set_contextual_locales_from_guild(self.bot, guild)
                await self._sweep_scrims(guild)
                await self._inhouse_recover_dirty_results(guild)
            except Exception:
                log.exception("Fallo en el TTL de scrims del servidor %s", guild.id)
        if self._arencup_task is None or self._arencup_task.done():
            self._arencup_task = asyncio.create_task(self._arencup_recover())
        self._nan_kick()

    def _nan_kick(self):
        if self._nan_task is None or self._nan_task.done():
            self._nan_task = asyncio.create_task(self._nan_recover())

    async def _nan_recover(self):
        try:
            guild_ids = [guild.id for guild in self.bot.guilds if not await self.bot.cog_disabled_in_guild(self, guild)]
            for job_id in await self._identity_call(self.nan_store.pending, guild_ids):
                try:
                    completed = await self.nan_processor.process(job_id)
                    if completed:
                        info = await self._identity_call(self.nan_store.notification_context, job_id)
                        guild = self.bot.get_guild(info["guild_id"]) if info else None
                        thread = guild.get_thread(info["thread_id"]) if guild and info["thread_id"] else None
                        if thread:
                            try:
                                await thread.send(_("Screenshot recognition #{job} is ready. Participants can use /nan review.").format(job=job_id))
                            except discord.HTTPException:
                                log.warning("Could not publish recognition notice for job %s", job_id)
                            if info["auto_propose"] and await self._identity_call(self.nan_store.auto_propose_allowed, job_id):
                                try:
                                    warning = await self._nan_propose_in_thread(guild, thread, info["actor_id"], job_id)
                                    if warning:
                                        log.warning("Recognized result proposed but controls or notification failed for job %s", job_id)
                                except (ValueError, sqlite3.Error, discord.HTTPException):
                                    log.warning("Could not propose recognized result for job %s", job_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("NaN recognition failed for job %s", job_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("NaN recognition recovery failed")

    @commands.Cog.listener()
    async def on_message(self, message):
        if not message.guild or message.author.bot or not message.attachments:
            return
        try:
            if await self.bot.cog_disabled_in_guild(self, message.guild):
                return
            game_id = await self._identity_call(self.nan_store.eligible_thread, message.guild.id, message.channel.id, message.author.id)
            if not game_id:
                return
            jobs = []
            for attachment in message.attachments[:3]:
                if not 0 < attachment.size <= 8 * 1024 * 1024 or not (attachment.content_type or "").lower().startswith("image/"):
                    continue
                image = await attachment.read()
                nan_image_type(image)
                jobs.append(await self._identity_call(self.nan_store.enqueue, message.guild.id, game_id, message.author.id, image, None, message.channel.id, message.id, attachment.url))
            if not jobs:
                return
            await message.channel.send(_("Screenshot recognition queued: {jobs}. Review with /nan review.").format(jobs=", ".join(f"#{job}" for job in jobs)))
            self._nan_kick()
        except (ValueError, sqlite3.Error, discord.HTTPException):
            log.warning("Could not queue a recognition screenshot")

    async def _arencup_recover(self) -> None:
        """Retry drafts independently of the local match lifecycle."""
        try:
            guild_ids = [guild.id for guild in self.bot.guilds if not await self.bot.cog_disabled_in_guild(self, guild)]
            for entry in await self._identity_call(self.arencup_store.uncaptured_games, 50, guild_ids):
                try:
                    await self._identity_call(self.arencup_store.capture_match, entry["guild_id"], entry["game_id"], build_bo1_payload)
                except (ValueError, sqlite3.Error):
                    log.warning("Could not capture draft for game %s in guild %s", entry["game_id"], entry["guild_id"])
            for entry in await self._identity_call(self.arencup_store.work_items, 50, None, guild_ids):
                guild_id, game_id = entry["guild_id"], entry["game_id"]
                try:
                    guild = self.bot.get_guild(guild_id)
                    if not guild or await self.bot.cog_disabled_in_guild(self, guild):
                        continue
                    job = await self._identity_call(self.arencup_store.get, guild_id, game_id)
                    local = await self._identity_call(self.arencup_store.local_result, guild_id, game_id)
                    if not local:
                        continue
                    if job["state"] == "pending":
                        if local["status"] != "playing" and not job["creation_attempted"]:
                            await self._identity_call(self.arencup_store.cancel_unattempted, guild_id, game_id)
                            continue
                        await self.arencup.process_creation(guild_id, game_id)
                        job = await self._identity_call(self.arencup_store.get, guild_id, game_id)
                    delivered = True
                    if local["status"] == "playing":
                        captains = await self._identity_call(self.arencup_store.refresh_captains, guild_id, game_id)
                        job = await self._identity_call(self.arencup_store.get, guild_id, game_id)
                        for side in ("a", "b"):
                            if job["delivered_" + side]:
                                continue
                            member = guild.get_member(captains["captain_" + side]) if captains else None
                            if member is None:
                                delivered = False
                                continue
                            role = "blue_captain" if side == local["blue_side"] else "red_captain"
                            try:
                                link = await self.arencup.role_link(guild_id, game_id, member.id, role)
                                await member.send(_("Your private ArenCup captain link for game #{game}: {link}\nIn Inhouses, the TOP player is the draft captain.").format(game=game_id, link=link))
                                await self._identity_call(self.arencup_store.mark_delivered, guild_id, game_id, side)
                            except (PermissionError, ValueError, discord.HTTPException):
                                delivered = False
                        if not job["delivered_spectator"]:
                            channel_id = await self._identity_call(self.arencup_store.public_channel, guild_id, game_id)
                            channel = guild.get_channel(channel_id) if channel_id else None
                            if channel is None:
                                delivered = False
                            else:
                                try:
                                    link = await self.arencup.role_link(guild_id, game_id, 0, "spectator")
                                    embed = discord.Embed(title=_("ArenCup draft · Game #{game}").format(game=game_id), description=_("[Watch the draft]({link})").format(link=link))
                                    await channel.send(embed=embed)
                                    await self._identity_call(self.arencup_store.mark_delivered, guild_id, game_id, "spectator")
                                except (PermissionError, ValueError, discord.HTTPException):
                                    delivered = False
                    synced = await self.arencup.poll(guild_id, game_id)
                    await self._identity_call(self.arencup_store.schedule, guild_id, game_id, bool(synced and delivered), None, local.get("revision"))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Do not log API bodies, tokens, or private URLs.
                    log.warning("ArenCup recovery failed for game %s in guild %s", game_id, guild_id)
                    await self._identity_call(self.arencup_store.schedule, guild_id, game_id, False)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("ArenCup recovery could not be completed")

    async def _arencup_match_started(self, guild_id, game_id) -> None:
        try:
            await self._identity_call(self.arencup_store.capture_match, guild_id, game_id, build_bo1_payload)
            if self._arencup_task is None or self._arencup_task.done():
                self._arencup_task = asyncio.create_task(self._arencup_recover())
        except Exception:
            log.warning("Could not schedule ArenCup for game %s in guild %s", game_id, guild_id)

    @tasks.loop(minutes=1)
    async def expire_loop(self) -> None:
        await self._sweep_all()

    # --------------------------------------------------------------- commands

    @commands.hybrid_group(name="nan")
    async def nan_commands(self, ctx: commands.Context) -> None:
        """Review screenshot recognition for a match."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, _("Use /nan review with a recognition job ID."))

    @nan_commands.command(name="policy")
    async def nan_policy(self, ctx: commands.Context, days: int, primary_daily_limit: int, fallback_daily_limit: int = 0, models: str = "qwen4-35b-a3b,gemma4,qwen3.6", allow_other_models: bool = False, billing_authorized: bool = False) -> None:
        """Set the owner-authorized daily request limits and expiration."""
        if ctx.author.id not in self.bot.owner_ids:
            await self._reply(ctx, _("Only the bot owner can set the recognition consumption policy."))
            return
        if not 0 <= days <= 30:
            await self._reply(ctx, _("Policy duration must be between 0 and 30 days."))
            return
        try:
            until = int(time.time()) + days * 86400 if days else 0
            selected = [model.strip() for model in models.split(",")]
            await self._identity_call(self.nan_store.configure_policy, ctx.author.id, selected, until, fallback_daily_limit > 0, fallback_daily_limit, primary_daily_limit, allow_other_models, billing_authorized)
            self._nan_kick()
            await self._reply(ctx, _("Recognition policy saved. Limits count requests globally per UTC day; billing must be explicitly authorized."))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Invalid recognition policy."))

    @nan_commands.command(name="settings")
    async def nan_settings(self, ctx: commands.Context, enabled: bool, scrims: bool, inhouses: bool, auto_propose: bool = False) -> None:
        """Configure recognition for this server."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        await self._identity_call(self.nan_store.configure_guild, guild.id, enabled, scrims, inhouses, auto_propose, ctx.author.id)
        self._nan_kick()
        await self._reply(ctx, _("Recognition settings saved."))

    @nan_commands.command(name="usage")
    async def nan_usage(self, ctx: commands.Context) -> None:
        """Show owner-only global request reservations and reported tokens."""
        if ctx.author.id not in self.bot.owner_ids:
            await self._reply(ctx, _("Only the bot owner can view recognition usage."))
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to view recognition usage privately."))
            return
        await ctx.interaction.response.defer(ephemeral=True, thinking=True)
        usage = await self._identity_call(self.nan_store.usage)
        tokens = usage["tokens"]
        message = _("UTC today · primary requests reserved: {primary} · fallback requests reserved: {fallback}\nTokens reported in saved responses: {tokens}. Reservations and reported tokens are not a billing statement.").format(primary=usage["primary_calls_reserved"], fallback=usage["fallback_calls_reserved"], tokens=tokens["total_tokens"])
        ledger = usage["call_ledger"]
        message += "\n" + _("Calls started: {calls}; missing token usage: {unknown}; tokens reported in call ledger: {tokens}. Charges may be unknown.").format(calls=ledger["calls"], unknown=ledger["unknown"], tokens=ledger["total_tokens"])
        try:
            provider = await self.nan_client.provider_usage()
            await self._identity_call(self.nan_store.record_provider_usage, provider)
            message += "\n" + _("Provider account snapshot · allowance: {allowance} · used: {used} · remaining: {remaining} · packs: {pack_credits}. This is account-wide and is not a spending limit.").format(**provider)
        except (NanError, sqlite3.Error):
            message += "\n" + _("Provider usage is unavailable; local reservations and unknown charges remain recorded.")
        await self._reply(ctx, message)

    @nan_commands.command(name="queue")
    async def nan_queue(self, ctx: commands.Context, queue_id: int, enabled: bool) -> None:
        """Enable recognition for one inhouse queue."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            await self._identity_call(self.nan_store.configure_queue, guild.id, queue_id, enabled, ctx.author.id)
            self._nan_kick()
            await self._reply(ctx, _("Recognition queue setting saved."))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Queue not found."))

    @nan_commands.command(name="retry")
    async def nan_retry(self, ctx: commands.Context, job_id: int) -> None:
        """Retry a failed recognition without repeating a paid fallback."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        if not await self._identity_call(self.nan_store.retry, guild.id, job_id, ctx.author.id):
            await self._reply(ctx, _("Recognition job cannot be retried."))
            return
        self._nan_kick()
        await self._reply(ctx, _("Recognition retry scheduled."))

    @nan_commands.command(name="status")
    async def nan_status(self, ctx: commands.Context, job_id: int) -> None:
        """Show a recognition job's status to its participants."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            job = await self._identity_call(self.nan_store.job_status, guild.id, job_id, ctx.author.id)
            labels = {"pending": _("Waiting for processing or owner policy"), "running": _("Processing"), "done": _("Ready for review"), "failed": _("Failed; manual results remain available")}
            status = labels.get(job["status"], _("Unavailable"))
            if job["error_code"]:
                status += f" · {discord.utils.escape_markdown(job['error_code'])}"
            if job["status"] == "pending" and job["next_attempt"] > int(time.time()):
                status += " · " + _("Retry {time}").format(time=f"<t:{job['next_attempt']}:R>")
            await self._reply(ctx, _("Recognition #{job}: {status}").format(job=job_id, status=status))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Recognition result unavailable."))

    @nan_commands.command(name="review")
    async def nan_review(self, ctx: commands.Context, job_id: int) -> None:
        """Review recognized information privately."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to review recognition privately."))
            return
        try:
            data = await self.nan_processor.rematch(guild.id, job_id, ctx.author.id)
            result = data["result"]
            winner = {"blue": _("Blue"), "red": _("Red")}.get(result.get("winner"), _("Not agreed"))
            embed = discord.Embed(title=_("Screenshot recognition · game #{game}").format(game=data["game_id"]), description=_("Winner: {winner}").format(winner=winner))
            duration = result.get("duration_seconds")
            if isinstance(duration, int) and not isinstance(duration, bool):
                embed.add_field(name=_("Duration"), value=f"{duration // 60}:{duration % 60:02d}", inline=False)
            if result.get("winner") is None and result.get("fallback_winner") in ("blue", "red"):
                fallback = _("Blue") if result["fallback_winner"] == "blue" else _("Red")
                embed.add_field(name=_("Fallback suggestion"), value=_("{winner} · unconfirmed; use the manual result controls if correct.").format(winner=fallback), inline=False)
            if result.get("primary_suggestions"):
                for model, observation in list(result["primary_suggestions"].items())[:3]:
                    safe_model = discord.utils.escape_mentions(discord.utils.escape_markdown(str(model)))[:100]
                    suggestion = {"blue": _("Blue"), "red": _("Red")}.get(observation.get("winner"), _("Unknown"))
                    entries = []
                    for player in observation.get("players", [])[:10]:
                        name = discord.utils.escape_mentions(discord.utils.escape_markdown(player.get("name") or player.get("champion") or _("Unknown player")))[:100]
                        side = "🔵" if player.get("side") == "blue" else "🔴"
                        entries.append(f"{side} {name}")
                    details = f"{suggestion}\n" + " · ".join(entries)
                    embed.add_field(name=_("Model responses · review manually") + f" · {safe_model}", value=details[:1024], inline=False)
            fallback_data = result.get("fallback_suggestion") or {}
            if fallback_data:
                duration = fallback_data.get("duration_seconds")
                if isinstance(duration, int) and not isinstance(duration, bool):
                    embed.add_field(name=_("Fallback duration · unconfirmed"), value=f"{duration // 60}:{duration % 60:02d}", inline=False)
                for player in fallback_data.get("players", [])[:10]:
                    name = discord.utils.escape_mentions(discord.utils.escape_markdown(player.get("name") or _("Unknown player")))
                    champion = discord.utils.escape_mentions(discord.utils.escape_markdown(player.get("champion") or "—"))
                    stats = "/".join(str(player.get(key)) if player.get(key) is not None else "—" for key in ("kills", "deaths", "assists"))
                    cs = str(player["cs"]) if player.get("cs") is not None else "—"
                    gold = str(player["gold"]) if player.get("gold") is not None else "—"
                    side = _("Blue") if player.get("side") == "blue" else _("Red")
                    embed.add_field(name=_("Fallback · {side} · {name}").format(side=side, name=name)[:256], value=_("{champion} · K/D/A {stats} · CS {cs} · Gold {gold}\nUnconfirmed suggestion; not assigned to a player.").format(champion=champion, stats=stats, cs=cs, gold=gold)[:1024], inline=False)
            for player in result.get("players", [])[:10]:
                name = discord.utils.escape_mentions(discord.utils.escape_markdown(player.get("name") or _("Unknown player")))
                champion = discord.utils.escape_mentions(discord.utils.escape_markdown(player.get("champion") or "—"))
                stats = "/".join(str(player.get(key)) if player.get(key) is not None else "—" for key in ("kills", "deaths", "assists"))
                cs = str(player["cs"]) if player.get("cs") is not None else "—"
                gold = str(player["gold"]) if player.get("gold") is not None else "—"
                identity = player.get("identity") or {}
                status = _("Identified") if identity.get("user_id") else _("Unresolved")
                if identity.get("candidate") == ctx.author.id:
                    status = _("Possible new Riot ID: review your accounts")
                icon = "🔵" if player.get("side") == "blue" else "🔴"
                embed.add_field(name=f"{icon} {name}"[:256], value=_("{champion} · K/D/A {stats} · CS {cs} · Gold {gold}\n{status}").format(champion=champion, stats=stats, cs=cs, gold=gold, status=status)[:1024], inline=False)
            can_propose = bool(result.get("winner") and data["game_status"] == "playing" and data["result_state"] == "none")
            has_candidates = any((player.get("identity") or {}).get("candidate") == ctx.author.id for player in result.get("players", []) if isinstance(player, dict))
            await self._reply(ctx, embed=embed, view=NanReviewView(self, job_id, ctx.author.id, can_propose, has_candidates))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Recognition result unavailable."))

    @nan_commands.command(name="upload")
    async def nan_upload(self, ctx: commands.Context, attachment: discord.Attachment) -> None:
        """Submit an attached screenshot from the current match thread."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            game_id = await self._identity_call(self.nan_store.eligible_thread, guild.id, ctx.channel.id, ctx.author.id)
            if not game_id or not 0 < attachment.size <= 8 * 1024 * 1024 or not (attachment.content_type or "").lower().startswith("image/"):
                raise ValueError("Invalid screenshot or match")
            image = await attachment.read()
            nan_image_type(image)
            message_id = ctx.message.id if ctx.message else ctx.interaction.id
            job = await self._identity_call(self.nan_store.enqueue, guild.id, game_id, ctx.author.id, image, None, ctx.channel.id, message_id, attachment.url)
            self._nan_kick()
            await self._reply(ctx, _("Screenshot recognition queued: #{job}. Review with /nan review.").format(job=job))
        except (ValueError, sqlite3.Error, discord.HTTPException):
            await self._reply(ctx, _("Could not queue the screenshot."))

    @nan_commands.command(name="propose")
    async def nan_propose(self, ctx: commands.Context, job_id: int) -> None:
        """Propose the agreed winner for the other team to confirm."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            warning = await self._nan_propose_in_thread(guild, ctx.channel, ctx.author.id, job_id)
            await self._reply(ctx, warning or _("Result proposed; awaiting the opposing side."))
        except (ValueError, MatchError, sqlite3.Error):
            await self._reply(ctx, _("The recognition is unavailable, ambiguous or outdated."))

    async def _nan_propose_in_thread(self, guild, channel, user_id, job_id):
        data = await self._identity_call(self.nan_store.result_for_participant, guild.id, job_id, user_id)
        if not data["thread_id"] or channel.id != data["thread_id"]:
            raise ValueError("Use the match thread")
        report_id = await self.nan_processor.propose_result(guild.id, job_id, user_id, self.matches)
        if data["mode"] == "scrim":
            try:
                panel = await channel.send(_("A recognized result was proposed. The opposing team must confirm or dispute."), view=ResultDecisionView(self))
                await self._identity_call(self.training.bind_control, guild.id, data["encounter_id"], panel.id, data["game_id"], None, report_id)
            except (discord.HTTPException, sqlite3.Error):
                return _("Result proposed, but confirmation controls could not be published. Use the pending-result recovery command.")
        else:
            try:
                await channel.send(_("A recognized result was proposed. The opposing team must confirm or dispute using the lobby controls."))
            except discord.HTTPException:
                return _("Result proposed, but the lobby notification could not be published.")
        return None

    async def _nan_apply_stats_in_thread(self, guild, channel, user_id, job_id):
        data = await self.nan_processor.rematch(guild.id, job_id, user_id)
        if not data["thread_id"] or channel.id != data["thread_id"]:
            raise ValueError("Use the match thread")
        return await self._identity_call(self.nan_store.apply_stats, guild.id, job_id, user_id)

    @nan_commands.command(name="stats")
    async def nan_stats(self, ctx: commands.Context, job_id: int) -> None:
        """Save unambiguous statistics without overwriting existing entries."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            count = await self._nan_apply_stats_in_thread(guild, ctx.channel, ctx.author.id, job_id)
            await self._reply(ctx, _("Saved statistics for {count} players.").format(count=count))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("The recognition is unavailable, ambiguous or outdated."))

    @commands.hybrid_group(name="arencup")
    async def arencup_commands(self, ctx: commands.Context) -> None:
        """Configure and recover ArenCup drafts."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, _("ArenCup drafts are optional. Ask an administrator to configure them."))

    @arencup_commands.command(name="authorize")
    async def arencup_authorize(self, ctx: commands.Context, organization_id: str) -> None:
        """Authorize this server's organization (bot owner only)."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if ctx.author.id not in self.bot.owner_ids:
            await self._reply(ctx, _("Only the bot owner can authorize an ArenCup organization."))
            return
        await ctx.defer(ephemeral=True)
        try:
            await self.arencup_client.verify_scope(organization_id, f"discord:{guild.id}")
            await self._identity_call(self.arencup_store.authorize_organization, guild.id, organization_id, ctx.author.id)
        except Exception:
            await self._reply(ctx, _("Could not authorize the organization. Check the shared token and its scope."))
            return
        await self._reply(ctx, _("Organization authorized. An administrator can configure drafts."))

    @arencup_commands.command(name="configure")
    async def arencup_configure(self, ctx: commands.Context, config_id: str, enabled: bool) -> None:
        """Enable or disable the authorized ArenCup organization."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        await ctx.defer(ephemeral=True)
        try:
            mapping = await self._identity_call(self.arencup_store.authorization, guild.id)
            if not mapping:
                raise ValueError("Missing owner authorization")
            if enabled:
                await self.arencup.enable(guild.id, mapping["organization_id"], config_id, True)
            else:
                await self._identity_call(self.arencup_store.configure, guild.id, mapping["organization_id"], config_id, False)
        except Exception:
            await self._reply(ctx, _("Could not configure ArenCup. Check the owner authorization, token scope and configuration."))
            return
        await self._reply(ctx, _("ArenCup configuration saved. Enable the desired modes and queues separately."))

    @arencup_commands.command(name="mode")
    async def arencup_mode(self, ctx: commands.Context, mode: str, enabled: bool) -> None:
        """Enable drafts for scrim or inhouse games."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            await self._identity_call(self.arencup_store.set_mode_enabled, guild.id, mode.casefold(), enabled)
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Choose scrim or inhouse and configure ArenCup first."))
            return
        await self._reply(ctx, _("ArenCup mode updated."))

    @arencup_commands.command(name="queue")
    async def arencup_queue(self, ctx: commands.Context, queue_id: int, enabled: bool) -> None:
        """Enable drafts for a particular inhouse queue."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        try:
            await self._identity_call(self.arencup_store.set_queue_enabled, guild.id, queue_id, enabled)
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Queue not found."))
            return
        await self._reply(ctx, _("ArenCup queue setting updated."))

    @arencup_commands.command(name="link")
    async def arencup_link(self, ctx: commands.Context, game_id: int, role: str = "captain") -> None:
        """Recover a private captain or staff draft link."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to receive the link privately."))
            return
        await ctx.defer(ephemeral=True)
        try:
            job = await self._identity_call(self.arencup_store.get, guild.id, game_id)
            local = await self._identity_call(self.arencup_store.local_result, guild.id, game_id)
            if not job or not local:
                raise ValueError("Unavailable")
            role = role.casefold()
            if role == "captain":
                captains = await self._identity_call(self.arencup_store.captains, guild.id, game_id)
                side = next((side for side in ("a", "b") if captains and captains["captain_" + side] == ctx.author.id), None)
                if not side:
                    raise PermissionError("Unavailable")
                role = "blue_captain" if side == local["blue_side"] else "red_captain"
            if role not in ("blue_captain", "red_captain", "manager", "stream", "spectator"):
                raise ValueError("Unavailable")
            staff = await self.bot.is_mod(ctx.author) if role in ("manager", "stream") else False
            async def staff_check():
                member = guild.get_member(ctx.author.id)
                return bool(member and await self.bot.is_mod(member))
            link = await self.arencup.role_link(guild.id, game_id, ctx.author.id, role, staff=staff, staff_check=staff_check)
        except Exception:
            await self._reply(ctx, _("Draft link unavailable or you do not have permission. Try again later."))
            return
        await self._reply(ctx, _("Your ArenCup link: {link}").format(link=link))

    @arencup_commands.command(name="champions")
    async def arencup_champions(self, ctx: commands.Context) -> None:
        """Show champion picks and bans from completed drafts."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        rows = await self._identity_call(self.arencup_store.champion_stats, guild.id, 20)
        lines = [f"{discord.utils.escape_markdown(r['championName'])}: {r['picks']} picks · {r['bans']} bans · {r['wins']}W/{r['losses']}L" for r in rows]
        await self._reply(ctx, embed=discord.Embed(title=_("ArenCup champions"), description="\n".join(lines) or _("No draft statistics yet.")))

    @arencup_commands.command(name="draft")
    async def arencup_draft(self, ctx: commands.Context, game_id: int) -> None:
        """Show the last synchronized picks, bans and lineups."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (await self._identity_call(self.arencup_store.is_player, guild.id, game_id, ctx.author.id) or await self.bot.is_mod(ctx.author)):
            await self._reply(ctx, _("Draft details are only available to participants and moderators."))
            return
        observation = await self._identity_call(self.arencup_store.observation, guild.id, game_id)
        if not observation:
            await self._reply(ctx, _("No draft details have been synchronized yet."))
            return
        embed = discord.Embed(title=_("ArenCup draft · Game #{game}").format(game=game_id), description=discord.utils.escape_markdown(observation["status"]))
        for side in ("blue", "red"):
            team = observation["data"]["teams"][side]
            lineup = observation["data"]["lineup"][side]
            picks = ", ".join(discord.utils.escape_markdown(item.get("championName") or item.get("championKey") or "—") for item in team["picks"])
            bans = ", ".join(discord.utils.escape_markdown(item.get("championName") or item.get("championKey") or "—") for item in team["bans"])
            players = ", ".join(discord.utils.escape_markdown(item.get("name") or "—") for item in lineup)
            text = _("Picks: {picks}\nBans: {bans}\nPlayers: {players}").format(picks=picks or "—", bans=bans or "—", players=players or "—")
            embed.add_field(name=side.capitalize(), value=text[:1024], inline=False)
        await self._reply(ctx, embed=embed)

    @arencup_commands.command(name="recover")
    async def arencup_recover(self, ctx: commands.Context, game_id: int) -> None:
        """Retry a pending draft synchronization."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not await self.bot.is_mod(ctx.author):
            await self._reply(ctx, _("Only moderators can recover drafts."))
            return
        if not await self._identity_call(self.arencup_store.retry, guild.id, game_id):
            await self._reply(ctx, _("No recoverable draft was found for this game."))
            return
        if self._arencup_task is None or self._arencup_task.done():
            self._arencup_task = asyncio.create_task(self._arencup_recover())
        await self._reply(ctx, _("Draft recovery scheduled. Use the private link command to obtain a new link."))

    @commands.hybrid_group(name="inhouse")
    async def inhouse(self, ctx: commands.Context) -> None:
        """Manage League of Legends inhouse games."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, _("Use /inhouse setup to create a queue, or use its buttons to join."))

    @inhouse.command(name="setup")
    async def inhouse_setup(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Start the queue setup wizard."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage queues."))
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to open the setup wizard."))
            return
        target = channel or ctx.channel
        await self._reply(ctx, _("Set up an inhouse queue in {channel}.").format(channel=target.mention), view=SetupView(self, guild.id, target.id, ctx.author.id))

    @inhouse.command(name="list")
    async def inhouse_list(self, ctx: commands.Context) -> None:
        """List this server's queues."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        queues = await self._identity_call(self.queues.list_queues, guild.id)
        lines = [f"#{q['id']} · {discord.utils.escape_markdown(q['name'])} · <#{q['channel_id']}>" for q in queues[:25]]
        await self._reply(ctx, embed=discord.Embed(title=_("Inhouse queues"), description="\n".join(lines) or "—", colour=COLOR_TEAM))

    @inhouse.command(name="join")
    async def inhouse_join(self, ctx: commands.Context, primary: str, queue_id: Optional[int] = None,
                           secondary: Optional[str] = None, fill: bool = False) -> None:
        """Join a queue with a primary and optional secondary position."""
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
        """Leave a waiting queue."""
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

    @inhouse.command(name="manage")
    async def inhouse_manage(self, ctx: commands.Context, queue_id: int, enabled: Optional[bool] = None,
                             ready_seconds: Optional[int] = None, cancel_pending: bool = True) -> None:
        """Open, close or configure a queue."""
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
        """Leave your duo and continue waiting alone."""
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
        """Confirm or decline an inhouse ready check."""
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

    @inhouse.command(name="dequeue")
    async def inhouse_dequeue(self, ctx: commands.Context, queue_id: int, member: discord.Member) -> None:
        """Staff: remove a waiting player from a queue."""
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

    @inhouse.command(name="suspend")
    async def inhouse_suspend(self, ctx: commands.Context, member: discord.Member, minutes: int, *, reason: str) -> None:
        """Staff: temporarily suspend participation."""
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

    @inhouse.command(name="unsuspend")
    async def inhouse_unsuspend(self, ctx: commands.Context, case_id: int, *, reason: str) -> None:
        """Staff: revoke an active suspension."""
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
        """Recover a private inhouse lobby."""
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
        """Show your inhouse match history."""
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
        """Show a competitive profile and recent rating changes."""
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
        """Show a page of the inhouse leaderboard."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await self._reply(ctx, embed=await self._inhouse_ranking_embed(guild.id, scope, max(0, page - 1)))

    @inhouse.command(name="ranking_post")
    async def inhouse_ranking_post(self, ctx: commands.Context, scope: int = 0, channel: Optional[discord.TextChannel] = None) -> None:
        """Create a persistent, paginated leaderboard."""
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

    @inhouse.command(name="rating_scope")
    async def inhouse_rating_scope(self, ctx: commands.Context, queue_id: int, independent: bool) -> None:
        """Choose global or independent ratings for future matches in a queue."""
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

    @inhouse.command(name="ranking_remove")
    async def inhouse_ranking_remove(self, ctx: commands.Context, message_id: int) -> None:
        """Stop maintaining a persistent leaderboard."""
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

    @inhouse.command(name="rating_config")
    async def inhouse_rating_config(self, ctx: commands.Context, scope: int, initial: float = 1000.0,
                                    k: float = 32.0, placement_k: float = 64.0, placement_games: int = 10,
                                    scale: float = 400.0) -> None:
        """Set versioned rating rules for future matches."""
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
        """Find your active ready checks and recoverable lobbies."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        rows = await self._identity_call(self.queues.player_reservations, guild.id, ctx.author.id)
        lines = [_("Reservation #{id} · {status} · use /inhouse lobby {id} when started").format(id=row["id"], status=row["status"]) for row in rows]
        await self._reply(ctx, embed=discord.Embed(title=_("Your active inhouses"), description="\n".join(lines) or "—", colour=COLOR_TEAM))

    @inhouse.command(name="restore")
    async def inhouse_restore(self, ctx: commands.Context, queue_id: int) -> None:
        """Staff: restore a deleted queue message."""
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
        """Propose the winning side in the current lobby."""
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
        """Confirm or dispute the current result."""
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
        """Attach a screenshot to the current inhouse match."""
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

    @inhouse.command(name="void")
    async def inhouse_void(self, ctx: commands.Context, game_id: int, *, reason: str) -> None:
        """Staff: void an inhouse match."""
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

    @inhouse.command(name="correct")
    async def inhouse_correct(self, ctx: commands.Context, game_id: int, winner: str, *, reason: str) -> None:
        """Staff: resolve or correct an inhouse result."""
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

    @commands.hybrid_group(name="scrims")
    async def scrims(self, ctx: commands.Context) -> None:
        """Scrims of League of Legends."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, self._scrims_help_text(ctx))

    @scrims.command(name="credentials")
    async def scrims_credentials(self, ctx: commands.Context, service: str, action: str = "set") -> None:
        """Set or remove an integration token privately; bot owner only."""
        if not await self.bot.is_owner(ctx.author):
            await self._reply(ctx, _("Only the bot owner can configure credentials."))
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to configure credentials privately."))
            return
        service, action = service.strip().casefold(), action.strip().casefold()
        if service not in CREDENTIAL_SERVICES or action not in ("set", "remove"):
            await self._reply(ctx, _("Choose nan or arencup and set or remove."))
            return
        if action == "set":
            await ctx.interaction.response.send_modal(CredentialModal(self.bot, ctx.author.id, service))
            return
        try:
            await self.bot.remove_shared_api_tokens(CREDENTIAL_SERVICES[service], "api_key")
        except Exception:
            await self._reply(ctx, _("Could not remove credentials."))
            return
        await self._reply(ctx, _("Credentials removed. Integration settings remain unchanged."))

    @scrims.group(name="identity")
    async def scrims_identity(self, ctx: commands.Context) -> None:
        """Manage your declared League of Legends identities."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, _("Use an identity subcommand to manage your accounts."))

    @scrims_identity.command(name="add")
    async def identity_add(self, ctx: commands.Context, *, name: str) -> None:
        """Add a Riot ID to your profile."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            self._invalidate_identity_views(ctx.author.id, guild.id)
            account_id = await self._identity_call(self.identity.add_account, guild.id, ctx.author.id, name)
        except ValueError:
            await self._reply(ctx, _("Enter a valid Riot ID in the form Name#Tag."))
            return
        except sqlite3.IntegrityError:
            await self._reply(ctx, _("That Riot ID is already registered in this server. Contact staff if this is incorrect."))
            return
        await self._reply(ctx, _("Account added (ID: {id}).").format(id=account_id))

    async def _identity_staff_action(self, guild_id, user_id, actor_id, action, account_id=None, name=None):
        value = (name or "").strip()
        if action != "view":
            self._invalidate_identity_views(user_id, guild_id)
        if action == "add" and value:
            await self._identity_call(self.identity.add_account, guild_id, user_id, value, False, actor_id)
        elif action == "rename" and account_id and value:
            await self._identity_call(self.identity.rename_account, guild_id, user_id, account_id, value, actor_id)
        elif action == "primary" and account_id:
            await self._identity_call(self.identity.set_primary, guild_id, user_id, account_id, actor_id)
        elif action == "retire" and account_id:
            await self._identity_call(self.identity.retire_account, guild_id, user_id, account_id, actor_id)
        elif action == "alias" and value:
            await self._identity_call(self.identity.add_alias, guild_id, user_id, value, actor_id)
        elif action == "remove_alias" and value:
            await self._identity_call(self.identity.remove_alias, guild_id, user_id, value, actor_id)
        elif action != "view":
            raise ValueError("Invalid identity action")
        return await self._identity_call(self.identity.list_profile, guild_id, user_id)

    @scrims_identity.command(name="staff")
    async def identity_staff(self, ctx: commands.Context, member: discord.Member, action: str,
                             account_id: Optional[int] = None, *, name: Optional[str] = None) -> None:
        """Staff: inspect or update a member's declared identities."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to open the private identity panel."))
            return
        if not await self.bot.is_mod(ctx.author):
            await self._reply(ctx, _("Only staff can manage identities."))
            return
        action = action.casefold().strip()
        if action != "view" and not await self._can_moderate_target(guild, ctx.author, member):
            await self._reply(ctx, _("You cannot moderate this member."))
            return
        await ctx.defer(ephemeral=True)
        try:
            profile = await self._identity_staff_action(guild.id, member.id, ctx.author.id, action, account_id, name)
            await self._reply(ctx, embed=profile_embed(profile))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Could not update the identity; check the action and conflicts."))

    @scrims_identity.command(name="panel")
    async def identity_panel(self, ctx: commands.Context) -> None:
        """Open your private identity panel."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if ctx.interaction is None:
            await self._reply(ctx, _("Use the slash command to open the private identity panel."))
            return
        await ctx.defer(ephemeral=True)
        try:
            profile = await self._identity_call(self.identity.list_profile, guild.id, ctx.author.id)
        except sqlite3.Error:
            log.exception("Could not load identity panel")
            await self._reply(ctx, _("Could not load your profile. Please try again."))
            return
        await self._reply(ctx, embed=profile_embed(profile),
                          view=IdentityPanel(self.identity, guild.id, ctx.author.id, profile, views=self._identity_views,
                                             is_active=lambda: self._identity_active, call=self._identity_call))

    @scrims_identity.command(name="rename")
    async def identity_rename(self, ctx: commands.Context, account_id: int, *, name: str) -> None:
        """Update an account's Riot ID without changing its identity."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            self._invalidate_identity_views(ctx.author.id, guild.id)
            await self._identity_call(self.identity.rename_account, guild.id, ctx.author.id, account_id, name)
        except ValueError:
            await self._reply(ctx, _("Account not found or Riot ID invalid."))
            return
        except sqlite3.IntegrityError:
            await self._reply(ctx, _("That Riot ID is already registered in this server. Contact staff if this is incorrect."))
            return
        await self._reply(ctx, _("Account updated; its previous name was retained."))

    @scrims_identity.command(name="primary")
    async def identity_primary(self, ctx: commands.Context, account_id: int) -> None:
        """Choose your primary account."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            self._invalidate_identity_views(ctx.author.id, guild.id)
            await self._identity_call(self.identity.set_primary, guild.id, ctx.author.id, account_id)
        except ValueError:
            await self._reply(ctx, _("Account not found."))
            return
        await self._reply(ctx, _("Primary account updated."))

    @scrims_identity.command(name="retire")
    async def identity_retire(self, ctx: commands.Context, account_id: int) -> None:
        """Retire an account while preserving its historical names."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            self._invalidate_identity_views(ctx.author.id, guild.id)
            await self._identity_call(self.identity.retire_account, guild.id, ctx.author.id, account_id)
        except ValueError:
            await self._reply(ctx, _("Account not found."))
            return
        await self._reply(ctx, _("Account retired."))

    @scrims_identity.command(name="alias")
    async def identity_alias(self, ctx: commands.Context, *, name: str) -> None:
        """Add a declared alias."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            self._invalidate_identity_views(ctx.author.id, guild.id)
            await self._identity_call(self.identity.add_alias, guild.id, ctx.author.id, name)
        except (ValueError, sqlite3.IntegrityError):
            await self._reply(ctx, _("Alias is invalid or already exists."))
            return
        await self._reply(ctx, _("Alias added."))

    @scrims_identity.command(name="unalias")
    async def identity_unalias(self, ctx: commands.Context, *, name: str) -> None:
        """Remove a declared alias."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            self._invalidate_identity_views(ctx.author.id, guild.id)
            await self._identity_call(self.identity.remove_alias, guild.id, ctx.author.id, name)
        except ValueError:
            await self._reply(ctx, _("Alias not found."))
            return
        await self._reply(ctx, _("Alias removed."))

    @scrims_identity.command(name="show")
    async def identity_show(self, ctx: commands.Context) -> None:
        """Show your declared accounts and aliases."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        profile = await self._identity_call(self.identity.list_profile, guild.id, ctx.author.id)
        accounts = [f"{account_id}: {name}" + (" ★" if primary else "") for account_id, name, primary in profile["accounts"]]
        aliases = profile["aliases"]
        history = [f"{account_id}: {name}" for account_id, name in profile["history"]]
        embed = discord.Embed(title=_("Your identity"), colour=COLOR_TEAM)
        embed.add_field(name=_("Accounts"), value="\n".join(accounts)[:1024] or "—", inline=False)
        embed.add_field(name=_("Aliases"), value=", ".join(aliases)[:1024] or "—", inline=False)
        embed.add_field(name=_("Account name history"), value="\n".join(history)[:1024] or "—", inline=False)
        await self._reply(ctx, embed=embed)

    @scrims.group(name="rating")
    async def scrims_rating(self, ctx: commands.Context) -> None:
        """Verify or repair a competitive rating scope."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, _("Use a rating verification or repair subcommand."))

    @scrims_rating.command(name="verify")
    async def scrims_rating_verify(self, ctx: commands.Context, scope: int = 0) -> None:
        """Compare a temporary copy with a complete rating replay."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage rating settings."))
            return
        await ctx.defer(ephemeral=True)
        try:
            valid = await self._identity_call(self.ratings.verify_scope, guild.id, scope)
            await self._identity_call(self.moderation.record_action, guild.id, ctx.author.id, "rating_verify", scope)
            await self._reply(ctx, _("Rating verification passed.") if valid else _("Rating verification found differences."))
        except (ValueError, sqlite3.Error, OSError):
            await self._reply(ctx, _("Could not verify the rating scope."))

    @scrims_rating.command(name="repair")
    async def scrims_rating_repair(self, ctx: commands.Context, scope: int = 0, confirm: bool = False) -> None:
        """Rebuild a competitive scope from its saved matches."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage rating settings."))
            return
        if not confirm:
            await self._reply(ctx, _("Confirm the full rating rebuild."))
            return
        await ctx.defer(ephemeral=True)
        try:
            await self._identity_call(self.ratings.repair_scope, guild.id, scope)
            await self._identity_call(self.moderation.record_action, guild.id, ctx.author.id, "rating_repair", scope)
            await self._refresh_inhouse_boards(guild)
            await self._reply(ctx, _("Rating scope rebuilt."))
        except (ValueError, sqlite3.Error):
            await self._reply(ctx, _("Could not repair the rating scope."))

    def _scrims_help_text(self, ctx: commands.Context) -> str:
        return _(
            "**Scrims**\n"
            "`{create}` — publish a new Scrim. `{list}` — list open publications.\n"
            "**New Scrims (S-ID):** use the publication buttons to join or accept. "
            "`{new_info} S-1` shows the publication; `{new_cancel} S-1` cancels it. "
            "Use `{training}` in the private thread for independent games, results and voluntary continuation.\n"
            "**Legacy Scrims (L-ID):** use `{info}`, `{join}`, `{leave}`, `{close}`, `{cancel}` or `{photo}` with an L-ID, for example L-1.\n"
            "`{team}` — manage teams. `{identity}` — manage player identity."
        ).format(
            create=_scrims_path(ctx, "create"),
            list=_scrims_path(ctx, "list"),
            info=_scrims_path(ctx, "info"),
            join=_scrims_path(ctx, "join"),
            leave=_scrims_path(ctx, "leave"),
            close=_scrims_path(ctx, "close"),
            cancel=_scrims_path(ctx, "cancel"),
            photo=_scrims_path(ctx, "photo"),
            new_info=_scrims_path(ctx, "training", "info"),
            new_cancel=_scrims_path(ctx, "training", "cancel"),
            training=_scrims_path(ctx, "training"),
            team=_scrims_path(ctx, "team"),
            identity=_scrims_path(ctx, "identity"),
        )

    async def _legacy_publication_id(self, ctx, value):
        scrim_id = _publication_id(value, "L")
        if scrim_id is None:
            await self._reply(ctx, _("Use a legacy Scrim ID such as L-1. New Scrims use S-IDs and publication buttons."))
        return scrim_id

    async def _training_current(self, interaction):
        if interaction.guild is None or getattr(interaction.channel, "type", None) != discord.ChannelType.private_thread:
            raise TrainingError("Use this in the private Scrim thread.")
        encounter = await self._identity_call(self.training.encounter_by_thread, interaction.guild.id, interaction.channel.id)
        if encounter is None:
            raise TrainingError("Use this in the private Scrim thread.")
        games = await self._identity_call(self.training.history, interaction.guild.id, encounter["id"])
        return encounter, games[-1] if games else None

    @staticmethod
    def _scrim_preferences(embed, details):
        low, high = details.get("tier_min"), details.get("tier_max")
        if low or high:
            value = f"{low or '—'} → {high or '—'}"
            embed.add_field(name=_("Rank range"), value=discord.utils.escape_mentions(discord.utils.escape_markdown(value)), inline=True)
        if details.get("fearless"):
            embed.add_field(name=_("Draft preference"), value=_("Fearless · preference only"), inline=True)

    async def _refresh_training_post(self, guild, channel, message_id):
        post = await self._identity_call(self.training.post_by_message, guild.id, message_id)
        if not post:
            return
        async with self._board_locks[(guild.id, -post["id"])]:
            post = await self._identity_call(self.training.post_by_message, guild.id, message_id)
            if not post:
                return
            details = json.loads(post["details"])
            embed = discord.Embed(title=_("Scrim search S-{id}").format(id=post["id"]),
                                  description=_("{side} is looking for {rival} · {time}").format(side=_side_kind_label(details["side"]), rival=_side_kind_label(details["looks_for"]), time=_fmt_when(post["start_at"])), colour=COLOR_TEAM)
            if details.get("contact"):
                embed.add_field(name=_("Contact"), value=details["contact"], inline=False)
            self._scrim_preferences(embed, details)
            for side in ("a", "b"):
                lines = [f"{self.position_icon(slot['lane'])} {slot['lane'].upper()}: <@{slot['user_id']}>" for slot in post["signups"] if slot["side"] == side]
                embed.add_field(name=_("Side {side}").format(side=side.upper()), value="\n".join(lines) or "—", inline=True)
            if post["status"] != "open":
                embed.add_field(name=_("Status"), value=_(post["status"].title()), inline=False)
            try:
                message = await channel.fetch_message(message_id)
                await message.edit(embed=embed, view=TrainingPostView(self) if post["status"] == "open" else None)
            except discord.HTTPException:
                log.warning("Could not refresh training publication %s", post["id"])

    async def _sync_closed_training_post(self, guild, post_id):
        """Remove a cancelled post or show its terminal state without controls."""
        async with self._board_locks[(guild.id, -post_id)]:
            post = await self._identity_call(self.training.get_post, guild.id, post_id)
            if post["status"] == "open":
                return False
            channel = guild.get_channel(post["channel_id"]) or guild.get_thread(post["channel_id"])
            if channel is None or not post["message_id"]:
                log.warning("Cannot synchronize Scrim publication (guild=%s, post=%s, status=%s, reason=channel-or-message-unavailable)", guild.id, post_id, post["status"])
                return False
            try:
                message = await channel.fetch_message(post["message_id"])
                if post["status"] == "cancelled":
                    try:
                        await message.delete()
                        return True
                    except discord.NotFound:
                        return True
                    except discord.HTTPException as exc:
                        log.warning("Cannot delete cancelled Scrim publication (guild=%s, post=%s, exception=%s); trying edit", guild.id, post_id, type(exc).__name__)
                embed = discord.Embed(title=_("Scrim search S-{id}").format(id=post_id),
                                      description=_("Status: {status}").format(status=_(post["status"].title())), colour=COLOR_TEAM)
                await message.edit(embed=embed, view=None)
                return True
            except discord.NotFound:
                return True
            except discord.HTTPException as exc:
                log.warning("Cannot synchronize Scrim publication (guild=%s, post=%s, status=%s, exception=%s)", guild.id, post_id, post["status"], type(exc).__name__)
                return False

    async def training_signup_interaction(self, interaction, message_id, side, lane):
        try:
            post = await self._identity_call(self.training.post_by_message, interaction.guild.id, message_id)
            if not post:
                raise TrainingError("Publication not found")
            await self._identity_call(self.training.signup, interaction.guild.id, post["id"], interaction.user.id, side, lane)
            await self._refresh_training_post(interaction.guild, interaction.channel, message_id)
            await interaction.followup.send(_('You joined the scrim search.'), ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'), ephemeral=True)

    async def training_leave_interaction(self, interaction):
        try:
            post = await self._identity_call(self.training.post_by_message, interaction.guild.id, interaction.message.id)
            if not post:
                raise TrainingError("Publication not found")
            await self._identity_call(self.training.leave_post, interaction.guild.id, post["id"], interaction.user.id)
            await self._refresh_training_post(interaction.guild, interaction.channel, interaction.message.id)
            await interaction.followup.send(_('You left the scrim search.'), ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'), ephemeral=True)

    async def _training_open_thread(self, guild, encounter_id, channel):
        encounter = await self._identity_call(self.training.get_encounter, guild.id, encounter_id)
        if encounter["thread_id"]:
            existing = guild.get_thread(encounter["thread_id"])
            if existing is None:
                try:
                    existing = await guild.fetch_channel(encounter["thread_id"])
                except discord.NotFound:
                    await self._identity_call(self.training.replace_missing_thread, guild.id, encounter_id, encounter["thread_id"])
            if existing is not None:
                return encounter["thread_id"]
        thread = await channel.create_thread(name=f"Scrim #{encounter_id}", type=discord.ChannelType.private_thread,
                                             invitable=False, auto_archive_duration=1440)
        try:
            games = await self._identity_call(self.training.history, guild.id, encounter_id)
            users = {encounter["captain_a"], encounter["captain_b"]}
            if games:
                users.update(slot["user_id"] for slot in games[-1]["lineups"])
            for user_id in users:
                member = guild.get_member(user_id) if user_id else None
                if member:
                    await thread.add_user(member)
            embed = discord.Embed(title=_("Scrim encounter #{id}").format(id=encounter_id),
                                  description=_("Side A: {a} · Side B: {b}. Use /scrims training slot to set lineups. Each game is independent.").format(a=f"<@{encounter['captain_a']}>", b=f"<@{encounter['captain_b']}>"), colour=COLOR_TEAM)
            if encounter.get("team_a_name") or encounter.get("team_b_name"):
                embed.add_field(name=_("Teams"), value=f"A: {encounter.get('team_a_name') or '—'} · B: {encounter.get('team_b_name') or '—'}", inline=False)
            panel = await thread.send(embed=embed, view=EncounterView(self))
            if games:
                await self._identity_call(self.training.bind_control, guild.id, encounter_id, panel.id, games[-1]["id"])
            await self._identity_call(self.training.set_thread, guild.id, encounter_id, thread.id)
        except Exception:
            try:
                await thread.edit(archived=True)
            except discord.HTTPException:
                log.warning("Could not archive unlinked training thread %s", thread.id)
            raise
        return thread.id

    async def training_accept_interaction(self, interaction):
        try:
            post = await self._identity_call(self.training.post_by_message, interaction.guild.id, interaction.message.id)
            if not post:
                raise TrainingError("Publication not found")
            details = json.loads(post["details"])
            teams = await self.config.guild(interaction.guild).teams()
            team_a = teams.get(str(details.get("team_id"))) if details.get("team_id") else None
            team_b = None
            if details.get("looks_for") == "team":
                found = self._find_by_user(teams, interaction.user.id)
                if not found or found[1].get("captain_id") != interaction.user.id:
                    raise TrainingError("Only the captain can accept a scrim.")
                if details.get("team_id") == int(found[0]):
                    raise TrainingError("You cannot accept your own scrim.")
                team_b = {"id": int(found[0]), "name": found[1].get("name", ""), "members": found[1].get("members", {})}
            def starters(team):
                return [int(uid) for uid, role in (team or {}).get("members", {}).items() if role in ("captain", "player")][:5]
            encounter_id = await self._identity_call(self.training.match, interaction.guild.id, post["id"], interaction.user.id, None, team_b, starters(team_a), starters(team_b), team_a)
            game_id = await self._identity_call(self.training.prepare_game, interaction.guild.id, encounter_id, interaction.user.id)
            try:
                await self._refresh_training_post(interaction.guild, interaction.channel, interaction.message.id)
            except discord.HTTPException:
                log.warning("Could not update matched training publication %s", post["id"])
            try:
                thread_id = await self._training_open_thread(interaction.guild, encounter_id, interaction.channel)
            except (discord.HTTPException, TrainingError):
                log.exception("Could not open private training thread")
                await interaction.followup.send(_('Scrim matched, but the private thread could not be created. Use /scrims training thread with encounter ID {id}.').format(id=encounter_id), ephemeral=True)
                return
            await interaction.followup.send(_('Scrim matched: <#{thread}> · game #{game}.').format(thread=thread_id, game=game_id), ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'), ephemeral=True)

    async def training_result_modal(self, interaction):
        try:
            encounter, game = await self._training_current(interaction)
            control = await self._identity_call(self.training.get_control, interaction.guild.id, interaction.message.id)
            if not game or game["status"] != "playing" or not control or control["encounter_id"] != encounter["id"] or control["game_id"] != game["id"]:
                raise TrainingError("This control is outdated")
            await interaction.response.send_message(_("Choose the winning side."), view=ResultChoice(self, game["id"], interaction.user.id), ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.response.send_message(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not load scrim.'), ephemeral=True)

    async def training_result_interaction(self, interaction, game_id, winner):
        try:
            encounter, game = await self._training_current(interaction)
            if not game or game["id"] != game_id:
                raise TrainingError("Game is no longer current")
            report_id = await self._identity_call(self.matches.report, interaction.guild.id, game_id, interaction.user.id, winner.strip().casefold(), f"discord:{interaction.id}")
            try:
                panel = await interaction.channel.send(_("Side {side} is proposed as winner. The opposing side must confirm or dispute.").format(side=winner.strip().upper()), view=ResultDecisionView(self))
                await self._identity_call(self.training.bind_control, interaction.guild.id, encounter["id"], panel.id, game_id, None, report_id)
            except (discord.HTTPException, sqlite3.Error):
                log.exception("Could not publish result controls")
            await interaction.followup.send(_("Result proposed; awaiting the opposing side."), ephemeral=True)
        except (TrainingError, MatchError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'), ephemeral=True)

    async def training_decision(self, interaction, accept):
        try:
            encounter, current_game = await self._training_current(interaction)
            control = await self._identity_call(self.training.get_control, interaction.guild.id, interaction.message.id)
            if not control or control["encounter_id"] != encounter["id"] or not control["report_id"]:
                raise MatchError("This control is outdated")
            await self._identity_call(self.matches.respond, interaction.guild.id, control["game_id"], interaction.user.id, control["report_id"], accept, f"discord:{interaction.id}")
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                log.warning("Could not disable result controls")
            message = _("Result confirmed.") if accept else _("Result disputed; staff must resolve it.")
            try:
                await interaction.channel.send(message)
            except discord.HTTPException:
                log.warning("Could not announce match result decision")
            await interaction.followup.send(message, ephemeral=True)
        except (TrainingError, MatchError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'), ephemeral=True)

    async def training_lineup_panel(self, interaction):
        try:
            encounter, game = await self._training_current(interaction)
            control = await self._identity_call(self.training.get_control, interaction.guild.id, interaction.message.id)
            if not game or not control or control["encounter_id"] != encounter["id"] or control["game_id"] != game["id"] or game["status"] != "preparing":
                raise TrainingError("This control is outdated")
            await interaction.followup.send(_("Choose a player and position for your side."), view=LineupView(self, interaction.user.id, game["id"]), ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not load scrim.'), ephemeral=True)

    async def training_slot_interaction(self, interaction, lane, player, game_id):
        try:
            encounter, game = await self._training_current(interaction)
            if not game or game["id"] != game_id:
                raise TrainingError("This control is outdated")
            member = interaction.guild.get_member(player.id)
            if member is None or member.bot:
                raise TrainingError("Choose a server member")
            side = "a" if interaction.user.id == encounter["captain_a"] else "b"
            previous_users = {slot["user_id"] for slot in game["lineups"] if slot["user_id"]}
            await self._identity_call(self.training.set_slot, interaction.guild.id, game["id"], interaction.user.id, side, lane, member.id)
            try:
                await interaction.channel.add_user(member)
                updated = (await self._identity_call(self.training.history, interaction.guild.id, encounter["id"]))[-1]
                current = {slot["user_id"] for slot in updated["lineups"] if slot["user_id"]}
                for user_id in previous_users - current - {encounter["captain_a"], encounter["captain_b"]}:
                    removed = interaction.guild.get_member(user_id)
                    if removed:
                        await interaction.channel.remove_user(removed)
            except discord.HTTPException:
                await interaction.followup.send(_("Lineup saved, but thread access could not be updated. Contact staff."), ephemeral=True)
                return
            await interaction.followup.send(_("Lineup updated for game #{id}.").format(id=game["id"]), ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'), ephemeral=True)

    async def training_button(self, interaction, action):
        try:
            encounter, game = await self._training_current(interaction)
            guild_id, actor, encounter_id = interaction.guild.id, interaction.user.id, encounter["id"]
            control = await self._identity_call(self.training.get_control, guild_id, interaction.message.id)
            if not game or not control or control["encounter_id"] != encounter_id or control["game_id"] != game["id"]:
                raise TrainingError("This control is outdated")
            if action == "start":
                started = await self._identity_call(self.training.start_game, guild_id, game["id"], actor)
                message = _("Game started.") if started else _("Lineup confirmed. Waiting for the other side.")
                if started:
                    await self._arencup_match_started(guild_id, game["id"])
                    await interaction.channel.send(message)
            elif action == "finish":
                await self._identity_call(self.training.close_encounter, guild_id, encounter_id, actor)
                message = _("Encounter closed; pending results are retained.")
                try:
                    await interaction.message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable closed encounter controls")
            elif action == "propose":
                timeout = await self.config.guild(interaction.guild).training_continuation_seconds()
                proposal_id = await self._identity_call(self.training.propose, guild_id, encounter_id, actor, int(time.time()) + timeout)
                message = _("Another game was proposed. The other side can accept or decline.")
                panel = await interaction.channel.send(message, view=EncounterView(self))
                await self._identity_call(self.training.bind_control, guild_id, encounter_id, panel.id, game["id"], proposal_id)
            else:
                if not control["proposal_id"]:
                    raise TrainingError("This control is outdated")
                result = await self._identity_call(self.training.respond, guild_id, control["proposal_id"], actor, action == "accept")
                message = _("Proposal: {status}.").format(status=result)
                if result == "accepted":
                    new_id = (await self._identity_call(self.training.history, guild_id, encounter_id))[-1]["id"]
                    message = _("Both sides accepted. Prepare game #{id}.").format(id=new_id)
                    panel = await interaction.channel.send(message, view=EncounterView(self))
                    await self._identity_call(self.training.bind_control, guild_id, encounter_id, panel.id, new_id)
            await interaction.followup.send(message, ephemeral=True)
        except (TrainingError, sqlite3.Error) as exc:
            await interaction.followup.send(_(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'), ephemeral=True)

    @scrims.group(name="training")
    async def scrims_training(self, ctx: commands.Context) -> None:
        """Manage individual Scrim games."""
        if ctx.invoked_subcommand is None:
            await self._reply(ctx, _('Use the scrim subcommands in the private encounter thread.'))

    @scrims_training.command(name="thread")
    async def training_thread(self, ctx: commands.Context, encounter_id: int) -> None:
        """Recover a missing private Scrim thread."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            encounter = await self._identity_call(self.training.get_encounter, guild.id, encounter_id)
            if ctx.author.id not in (encounter["captain_a"], encounter["captain_b"]) and not await self.bot.is_mod(ctx.author):
                raise TrainingError("Only an encounter representative can do this")
            post = await self._identity_call(self.training.get_post, guild.id, encounter["post_id"])
            channel = guild.get_channel(post["channel_id"])
            if channel is None:
                raise TrainingError("Publication channel not found")
            thread_id = await self._training_open_thread(guild, encounter_id, channel)
            await self._reply(ctx, _('Scrim thread: <#{id}>.').format(id=thread_id))
        except (TrainingError, discord.HTTPException, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not open private scrim thread.'))

    @scrims_training.command(name="finish")
    @_training_thread_command
    async def training_finish(self, ctx: commands.Context) -> None:
        """Finish this encounter while retaining pending results."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, current_game = await self._training_current(ctx)
            await self._identity_call(self.training.close_encounter, ctx.guild.id, encounter["id"], ctx.author.id, await self.bot.is_mod(ctx.author))
            await self._reply(ctx, _("Encounter closed; pending results are retained."))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="panel")
    @_training_thread_command
    async def training_panel(self, ctx: commands.Context) -> None:
        """Restore controls for the current Scrim game or proposal."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in preparation")
            if ctx.author.id not in (encounter["captain_a"], encounter["captain_b"]) and not await self.bot.is_mod(ctx.author):
                raise TrainingError("Only an encounter representative can do this")
            proposal = await self._identity_call(self.training.pending_proposal, ctx.guild.id, encounter["id"])
            message = await ctx.channel.send(_('Scrim controls restored.'), view=EncounterView(self))
            try:
                await self._identity_call(self.training.bind_control, ctx.guild.id, encounter["id"], message.id, game["id"], proposal["id"] if proposal else None)
            except Exception:
                try:
                    await message.edit(view=None)
                except discord.HTTPException:
                    log.warning("Could not disable unbound training controls")
                raise
            await self._reply(ctx, _('Scrim controls restored.'))
        except (TrainingError, sqlite3.Error, discord.HTTPException) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="recover")
    async def training_recover(self, ctx: commands.Context, encounter_id: int) -> None:
        """Reopen an abandoned encounter."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        try:
            await self._identity_call(self.training.reopen_encounter, guild.id, encounter_id, ctx.author.id, await self.bot.is_mod(ctx.author))
            await self._reply(ctx, _("Encounter reopened. Use the thread command if the thread is missing."))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="representative")
    async def training_representative(self, ctx: commands.Context, encounter_id: int, side: str, member: discord.Member) -> None:
        """Staff: replace an encounter representative."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        if not await self.bot.is_mod(ctx.author) or member.bot:
            await self._reply(ctx, _("Only staff can replace a representative."))
            return
        try:
            encounter = await self._identity_call(self.training.get_encounter, guild.id, encounter_id)
            await self._identity_call(self.training.replace_representative, guild.id, encounter_id, side.casefold(), member.id)
            thread = guild.get_thread(encounter["thread_id"]) if encounter["thread_id"] else None
            if thread:
                try:
                    await thread.add_user(member)
                    old_id = encounter["captain_a"] if side.casefold() == "a" else encounter["captain_b"]
                    games = await self._identity_call(self.training.history, guild.id, encounter_id)
                    current_ids = {slot["user_id"] for game in games[-1:] for slot in game["lineups"]}
                    old = guild.get_member(old_id) if old_id else None
                    if old and old_id not in current_ids:
                        await thread.remove_user(old)
                except discord.HTTPException:
                    await self._reply(ctx, _("Lineup saved, but thread access could not be updated. Contact staff."))
                    return
            await self._reply(ctx, _("Representative updated. Reopen or recover the thread if necessary."))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="timeout")
    async def training_timeout(self, ctx: commands.Context, minutes: int) -> None:
        """Set continuation proposal timeout in minutes."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not ctx.author.guild_permissions.manage_guild:
            await self._reply(ctx, _("Only admins can change this setting."))
            return
        if not 1 <= minutes <= 1440:
            await self._reply(ctx, _("Timeout must be between 1 and 1440 minutes."))
            return
        await self.config.guild(guild).training_continuation_seconds.set(minutes * 60)
        await self._reply(ctx, _("Continuation timeout updated."))

    @scrims_training.command(name="info")
    async def training_info(self, ctx: commands.Context, post_id: str) -> None:
        """Show a new Scrim publication by its S-ID."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        parsed = _publication_id(post_id, "S")
        if parsed is None:
            await self._reply(ctx, _("Use a new Scrim ID such as S-1."))
            return
        try:
            post = await self._identity_call(self.training.get_post, guild.id, parsed)
        except (TrainingError, sqlite3.Error):
            await self._reply(ctx, _("Scrim publication not found."))
            return
        if post.get("message_id"):
            link = f"https://discord.com/channels/{guild.id}/{post['channel_id']}/{post['message_id']}"
            await self._reply(ctx, _("Scrim S-{id} · {status}\nOpen the publication: {link}").format(id=parsed, status=post["status"], link=link))
        else:
            await self._reply(ctx, _("Scrim S-{id} · {status} · publication message unavailable.").format(id=parsed, status=post["status"]))

    @scrims_training.command(name="cancel")
    async def training_cancel(self, ctx: commands.Context, post_id: str) -> None:
        """Cancel an open Scrim publication."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        post_id = _publication_id(post_id, "S")
        if post_id is None:
            await self._reply(ctx, _("Use a new Scrim ID such as S-1."))
            return
        await ctx.defer(ephemeral=True)
        try:
            await self._identity_call(self.training.cancel_post, guild.id, post_id, ctx.author.id, await self.bot.is_mod(ctx.author))
        except TrainingError as exc:
            reasons = {"Publication is not open": "not-open-or-missing", "Only the author or staff can cancel this publication": "not-authorized"}
            reason = reasons.get(str(exc), "other")
            log.warning("Scrim cancellation rejected (guild=%s, post=%s, reason=%s, exception=%s)", guild.id, post_id, reason, type(exc).__name__)
            try:
                post = await self._identity_call(self.training.get_post, guild.id, post_id)
                if post["status"] != "open":
                    synced = await self._sync_closed_training_post(guild, post_id)
                    message = _("Scrim search is already {status}.").format(status=_(post["status"].title()))
                    if not synced:
                        message += " " + _("The saved status is unchanged, but the public message could not be updated. Contact staff.")
                    await self._reply(ctx, message)
                else:
                    await self._reply(ctx, _(str(exc)))
            except TrainingError:
                await self._reply(ctx, _("Scrim publication not found."))
            except Exception as error:
                log.error("Scrim cancellation recovery failed (guild=%s, post=%s, exception=%s)", guild.id, post_id, type(error).__name__)
                await self._reply(ctx, _("Could not check the Scrim status or update its public message. Contact staff."))
            return
        except Exception as exc:
            log.error("Scrim cancellation failed (guild=%s, post=%s, exception=%s)", guild.id, post_id, type(exc).__name__)
            await self._reply(ctx, _("Could not cancel the Scrim. Contact staff."))
            return
        try:
            synced = await self._sync_closed_training_post(guild, post_id)
        except Exception as exc:
            log.error("Cancelled Scrim message synchronization failed (guild=%s, post=%s, exception=%s)", guild.id, post_id, type(exc).__name__)
            synced = False
        message = _('Scrim search cancelled.')
        if not synced:
            message += " " + _("The saved status is unchanged, but the public message could not be updated. Contact staff.")
        await self._reply(ctx, message)

    @scrims_training.command(name="slot")
    @app_commands.choices(lane=[app_commands.Choice(name=x.title(), value=x) for x in LANE_ROLES])
    @_training_thread_command
    async def training_slot(self, ctx: commands.Context, lane: str, member: discord.Member) -> None:
        """Set a player and position for your side's current game."""
        await ctx.defer(ephemeral=True)
        try:
            if member.bot:
                raise TrainingError("Choose a server member")
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in preparation")
            side = "a" if ctx.author.id == encounter["captain_a"] else "b"
            previous_users = {slot["user_id"] for slot in game["lineups"] if slot["user_id"]}
            await self._identity_call(self.training.set_slot, ctx.guild.id, game["id"], ctx.author.id, side, lane.casefold(), member.id)
            thread = ctx.guild.get_thread(encounter["thread_id"])
            if thread:
                try:
                    await thread.add_user(member)
                    updated = (await self._identity_call(self.training.history, ctx.guild.id, encounter["id"]))[-1]
                    current = {slot["user_id"] for slot in updated["lineups"] if slot["user_id"]}
                    for user_id in previous_users - current - {encounter["captain_a"], encounter["captain_b"]}:
                        removed = ctx.guild.get_member(user_id)
                        if removed:
                            await thread.remove_user(removed)
                except discord.HTTPException:
                    await self._reply(ctx, _("Lineup saved, but thread access could not be updated. Contact staff."))
                    return
            await self._reply(ctx, _("Lineup updated for game #{id}.").format(id=game["id"]))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="blue")
    @_training_thread_command
    async def training_blue(self, ctx: commands.Context, side: str) -> None:
        """Set the blue side for the game being prepared (A or B)."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in preparation")
            await self._identity_call(self.training.set_blue_side, ctx.guild.id, game["id"], ctx.author.id, side.casefold())
            await self._reply(ctx, _("Blue side updated."))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="clear")
    @_training_thread_command
    async def training_clear(self, ctx: commands.Context, lane: str) -> None:
        """Clear a position on your side of the current lineup."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in preparation")
            side = "a" if ctx.author.id == encounter["captain_a"] else "b"
            previous = next((slot["user_id"] for slot in game["lineups"] if slot["side"] == side and slot["lane"] == lane.casefold()), None)
            await self._identity_call(self.training.clear_slot, ctx.guild.id, game["id"], ctx.author.id, lane.casefold())
            if previous and previous not in (encounter["captain_a"], encounter["captain_b"]):
                member = ctx.guild.get_member(previous)
                if member:
                    try:
                        await ctx.channel.remove_user(member)
                    except discord.HTTPException:
                        await self._reply(ctx, _("Lineup saved, but thread access could not be updated. Contact staff."))
                        return
            await self._reply(ctx, _("Lineup updated for game #{id}.").format(id=game["id"]))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="prepare")
    @_training_thread_command
    async def training_prepare(self, ctx: commands.Context, blue: str = "a") -> None:
        """Prepare the next accepted Scrim game."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, current_game = await self._training_current(ctx)
            game_id = await self._identity_call(self.training.prepare_game, ctx.guild.id, encounter["id"], ctx.author.id, blue.casefold())
            await self._reply(ctx, _("Prepare game #{id}.").format(id=game_id))
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="action")
    @app_commands.choices(action=[app_commands.Choice(name=x, value=x) for x in ("start", "propose", "accept", "decline")])
    @_training_thread_command
    async def training_action(self, ctx: commands.Context, action: str) -> None:
        """Start a game or manage a continuation proposal."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            action = action.casefold()
            if action == "start":
                if not game:
                    raise TrainingError("No game is in preparation")
                started = await self._identity_call(self.training.start_game, ctx.guild.id, game["id"], ctx.author.id)
                message = _("Game started.") if started else _("Lineup confirmed. Waiting for the other side.")
                if started:
                    await self._arencup_match_started(ctx.guild.id, game["id"])
                    await ctx.channel.send(message)
            elif action == "propose":
                timeout = await self.config.guild(ctx.guild).training_continuation_seconds()
                proposal_id = await self._identity_call(self.training.propose, ctx.guild.id, encounter["id"], ctx.author.id, int(time.time()) + timeout)
                message = _("Another game was proposed. The other side can accept or decline.")
                panel = await ctx.channel.send(message, view=EncounterView(self))
                await self._identity_call(self.training.bind_control, ctx.guild.id, encounter["id"], panel.id, game["id"], proposal_id)
            elif action in ("accept", "decline"):
                proposal = await self._identity_call(self.training.pending_proposal, ctx.guild.id, encounter["id"])
                if not proposal:
                    raise TrainingError("No active proposal")
                result = await self._identity_call(self.training.respond, ctx.guild.id, proposal["id"], ctx.author.id, action == "accept")
                message = _("Proposal: {status}.").format(status=result)
                if result == "accepted":
                    game_id = (await self._identity_call(self.training.history, ctx.guild.id, encounter["id"]))[-1]["id"]
                    message = _("Both sides accepted. Prepare game #{id}.").format(id=game_id)
                    panel = await ctx.channel.send(message, view=EncounterView(self))
                    await self._identity_call(self.training.bind_control, ctx.guild.id, encounter["id"], panel.id, game_id)
            else:
                raise TrainingError("Invalid Scrim action")
            await self._reply(ctx, message)
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not update scrim.'))

    @scrims_training.command(name="history")
    @_training_thread_command
    async def training_history(self, ctx: commands.Context, page: int = 1) -> None:
        """Show individual games in this Scrim encounter."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, current_game = await self._training_current(ctx)
            games = await self._identity_call(self.training.history, ctx.guild.id, encounter["id"])
            if page < 1 or (page > 1 and page > len(games)):
                raise TrainingError("Invalid history page")
            lines = []
            for game in games[page - 1:page]:
                lines.append(_("Game {number} · {status} · winner: {winner}").format(number=game["number"], status=game["status"], winner=game["winner"] or "—"))
                lines.append(_("Blue: {side}").format(side=game["blue_side"].upper()))
                if game.get("duration_seconds"):
                    duration = game["duration_seconds"]
                    lines.append(_("Duration: {duration}").format(duration=f"{duration // 60}:{duration % 60:02d}"))
                for side in ("a", "b"):
                    slots = [f"{self.position_icon(slot['lane'])} {slot['lane'].upper()}: <@{slot['user_id']}>" if slot["user_id"] else f"{self.position_icon(slot['lane'])} {slot['lane'].upper()}: —" for slot in game["lineups"] if slot["side"] == side]
                    lines.append(f"{side.upper()}: " + (", ".join(slots) or "—"))
                lines.append(_("Screenshots: {count}").format(count=len(game["photos"])))
                for stat in game["stats"]:
                    values = json.loads(stat["stats"])
                    lines.append(f"{stat['side'].upper()} {stat['lane']}: {values.get('champion', '')} {values.get('kills', '—')}/{values.get('deaths', '—')}/{values.get('assists', '—')} · CS {values.get('cs', '—')} · {values.get('gold', '—')}g")
            embed = discord.Embed(title=_('Scrim encounter #{id}').format(id=encounter["id"]), description="\n".join(lines)[:4000] or "—", colour=COLOR_TEAM)
            embed.set_footer(text=_("Page {page}").format(page=page))
            await self._reply(ctx, embed=embed)
        except (TrainingError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, TrainingError) else _('Could not load scrim.'))

    @scrims.command(name="profile")
    async def scrims_profile(self, ctx: commands.Context, member: Optional[discord.Member] = None) -> None:
        """Show match history by mode for a player."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        member = member or ctx.author
        matches = await self._identity_call(self.matches.player_history, guild.id, member.id)
        embed = discord.Embed(title=_("Match profile · {name}").format(name=member.display_name), colour=COLOR_TEAM)
        for mode, title in (("scrim", _("Scrims")), ("inhouse", _("Inhouses"))):
            rows = [row for row in matches if row["mode"] == mode]
            wins = sum(row["status"] == "finished" and row["winner"] == row["side"] for row in rows)
            losses = sum(row["status"] == "finished" and row["winner"] not in (None, row["side"]) for row in rows)
            lines = [f"#{row['id']} · {row['status']} · {row['side'].upper()}" for row in rows[:15]]
            value = _("Wins: {wins} · Losses: {losses}").format(wins=wins, losses=losses)
            count, kills, deaths, assists = _known_kda(rows)
            if count:
                value += "\n" + _("{count} games · K/D/A {kills}/{deaths}/{assists}").format(count=count, kills=kills, deaths=deaths, assists=assists)
            embed.add_field(name=title, value=value + "\n" + ("\n".join(lines) or "—"), inline=False)
        await self._reply(ctx, embed=embed)

    @scrims_training.command(name="correct")
    @_training_thread_command
    async def training_correct(self, ctx: commands.Context, game_id: int, winner: str, *, reason: str) -> None:
        """Staff: correct the result of a Scrim game."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, current_game = await self._training_current(ctx)
            if not await self.bot.is_mod(ctx.author):
                raise TrainingError("Only staff can correct a result")
            games = await self._identity_call(self.training.history, ctx.guild.id, encounter["id"])
            if game_id not in [game["id"] for game in games]:
                raise TrainingError("Game not found")
            await self._identity_call(self.matches.staff_result, ctx.guild.id, game_id, ctx.author.id, winner.casefold(), reason)
            await self._reply(ctx, _("Result recorded for game #{id}.").format(id=game_id))
        except (TrainingError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'))

    @scrims_training.command(name="result")
    @_training_thread_command
    async def training_result(self, ctx: commands.Context, winner: str) -> None:
        """Record the current game's winning side (A or B)."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in progress")
            report_id = await self._identity_call(self.matches.report, ctx.guild.id, game["id"], ctx.author.id, winner.casefold())
            try:
                panel = await ctx.channel.send(_("Side {side} is proposed as winner. The opposing side must confirm or dispute.").format(side=winner.upper()), view=ResultDecisionView(self))
                await self._identity_call(self.training.bind_control, ctx.guild.id, encounter["id"], panel.id, game["id"], None, report_id)
            except (discord.HTTPException, sqlite3.Error):
                log.exception("Could not publish result controls")
            await self._reply(ctx, _("Result proposed; awaiting the opposing side."))
        except (TrainingError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'))

    @scrims_training.command(name="void")
    @_training_thread_command
    async def training_void(self, ctx: commands.Context, *, reason: str) -> None:
        """Cancel the current Scrim game without a winner."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in progress")
            staff = await self.bot.is_mod(ctx.author)
            if game["status"] in ("playing", "finished"):
                if not staff:
                    raise TrainingError("Only staff can void a started game")
                await self._identity_call(self.matches.staff_void, ctx.guild.id, game["id"], ctx.author.id, reason)
            else:
                await self._identity_call(self.training.void_game, ctx.guild.id, game["id"], ctx.author.id, reason, staff)
            await self._reply(ctx, _("Game cancelled without a winner."))
        except (TrainingError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'))

    @scrims_training.command(name="pending")
    @_training_thread_command
    async def training_pending(self, ctx: commands.Context) -> None:
        """Restore controls for a pending result after a restart."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, game = await self._training_current(ctx)
            if not game:
                raise TrainingError("No game is in progress")
            pending = await self._identity_call(self.matches.pending_result, ctx.guild.id, game["id"])
            if not pending or pending["state"] != "pending":
                raise MatchError("No result is awaiting confirmation")
            panel = await ctx.channel.send(_("Side {side} is proposed as winner. The opposing side must confirm or dispute.").format(side=pending["winner"].upper()), view=ResultDecisionView(self))
            await self._identity_call(self.training.bind_control, ctx.guild.id, encounter["id"], panel.id, game["id"], None, pending["report_id"])
            await self._reply(ctx, _("Result controls restored."))
        except (TrainingError, MatchError, sqlite3.Error, discord.HTTPException) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'))

    @scrims_training.command(name="photo")
    @_training_thread_command
    async def training_photo(self, ctx: commands.Context, game_id: int, url: Optional[str] = None,
                             attachment: Optional[discord.Attachment] = None) -> None:
        """Attach an image URL to a game in this private encounter."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, current_game = await self._training_current(ctx)
            if ctx.channel.type != discord.ChannelType.private_thread:
                raise TrainingError("A private Scrim thread is required")
            games = await self._identity_call(self.training.history, ctx.guild.id, encounter["id"])
            if game_id not in [game["id"] for game in games]:
                raise TrainingError("Game not found")
            if attachment is None and ctx.message is not None and getattr(ctx.message, "attachments", None):
                attachment = ctx.message.attachments[0]
            if attachment is None and not (url or "").startswith("https://"):
                raise TrainingError("Use an HTTPS image URL")
            allowed = ctx.author.id in (encounter["captain_a"], encounter["captain_b"]) or await self.bot.is_mod(ctx.author)
            if not allowed:
                allowed = any(slot["user_id"] == ctx.author.id for game in games if game["id"] == game_id for slot in game["lineups"])
            if not allowed:
                raise TrainingError("Only participants or staff can add screenshots")
            embed = discord.Embed(title=_("Game #{id}").format(id=game_id), colour=COLOR_TEAM)
            if attachment is not None:
                file = await attachment.to_file()
                embed.set_image(url=f"attachment://{file.filename}")
                posted = await ctx.channel.send(embed=embed, file=file)
                photo_url = posted.attachments[0].url
            else:
                embed.set_image(url=url)
                posted = await ctx.channel.send(embed=embed)
                photo_url = url
            try:
                await self._identity_call(self.matches.add_photo, ctx.guild.id, game_id, ctx.author.id, ctx.channel.id, posted.id, photo_url, await self.bot.is_mod(ctx.author))
            except Exception:
                try:
                    await posted.delete()
                except discord.HTTPException:
                    log.warning("Could not remove unrecorded training screenshot")
                raise
            await self._reply(ctx, _("Screenshot saved."))
        except (TrainingError, MatchError, sqlite3.Error, discord.HTTPException) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _("Could not save screenshot."))

    @scrims_training.command(name="stats")
    @_training_thread_command
    async def training_stats(self, ctx: commands.Context, game_id: int, side: str, lane: str,
                             kills: int, deaths: int, assists: int, cs: int, gold: int, champion: str = "") -> None:
        """Record visible player statistics for a Scrim game."""
        await ctx.defer(ephemeral=True)
        try:
            encounter, current_game = await self._training_current(ctx)
            games = await self._identity_call(self.training.history, ctx.guild.id, encounter["id"])
            if game_id not in [game["id"] for game in games]:
                raise TrainingError("Game not found")
            if any(value < 0 for value in (kills, deaths, assists, cs, gold)):
                raise TrainingError("Statistics cannot be negative")
            stats = {"kills": kills, "deaths": deaths, "assists": assists, "cs": cs, "gold": gold, "champion": champion[:100]}
            await self._identity_call(self.matches.set_stats, ctx.guild.id, game_id, ctx.author.id, side.casefold(), lane.casefold(), stats, await self.bot.is_mod(ctx.author))
            await self._reply(ctx, _("Statistics saved."))
        except (TrainingError, MatchError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, (TrainingError, MatchError)) else _('Could not update scrim.'))

    @scrims.command(name="create")
    @app_commands.rename(side="lado", looks_for="busca", when="cuando", contact="contacto")
    @app_commands.choices(
        side=[app_commands.Choice(name="Equipo", value="team"), app_commands.Choice(name="Mix", value="mix"), app_commands.Choice(name="Abierto", value="open")],
        looks_for=[app_commands.Choice(name="Equipo", value="team"), app_commands.Choice(name="Mix", value="mix"), app_commands.Choice(name="Abierto", value="open")],
    )
    async def scrims_create(self, ctx: commands.Context, side: str = "mix", looks_for: str = "team",
                            when: str = "+60", contact: Optional[str] = None, tier_min: Optional[str] = None,
                            tier_max: Optional[str] = None, fearless: bool = False) -> None:
        """Publish a Scrim search; Fearless is a preference, not an enforced draft rule."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        side, looks_for = side.casefold(), looks_for.casefold()
        if side not in SIDE_KINDS or looks_for not in SIDE_KINDS:
            await self._reply(ctx, _("The side and the search must be team, mix or open."))
            return
        try:
            start = _parse_when(when, await self.config.guild(guild).timezone())
            if start <= int(time.time()) + 60:
                raise ValueError("time")
        except ValueError:
            await self._reply(ctx, _("The scrim must start in the future."))
            return
        team_id = None
        team_name = None
        if side == "team":
            found = await self._captain_team(ctx, guild)
            if found is None:
                return
            team_id = int(found[0])
            team_name = found[1].get("name")
        details = {"side": side, "looks_for": looks_for, "team_id": team_id,
                   "team_name": team_name, "contact": _clean(contact or "")[:100],
                   "tier_min": _clean(tier_min or "")[:30], "tier_max": _clean(tier_max or "")[:30], "fearless": fearless}
        post_id, message = None, None
        try:
            post_id = await self._identity_call(self.training.create_post, guild.id, ctx.author.id, ctx.channel.id, start, details)
            embed = discord.Embed(title=_("Scrim search S-{id}").format(id=post_id),
                                  description=_("{side} is looking for {rival} · {time}").format(side=_side_kind_label(side), rival=_side_kind_label(looks_for), time=_fmt_when(start)), colour=COLOR_TEAM)
            if details["contact"]:
                embed.add_field(name=_("Contact"), value=details["contact"], inline=False)
            self._scrim_preferences(embed, details)
            message = await ctx.send(embed=embed, view=TrainingPostView(self))
            await self._identity_call(self.training.set_post_message, guild.id, post_id, message.id)
        except (TrainingError, discord.HTTPException, sqlite3.Error):
            log.exception("Could not publish training search")
            if post_id is not None:
                try:
                    await self._identity_call(self.training.cancel_post, guild.id, post_id, ctx.author.id)
                except (TrainingError, sqlite3.Error):
                    log.exception("Could not cancel incomplete training publication")
            if message is not None:
                try:
                    await message.delete()
                except discord.HTTPException:
                    log.warning("Could not remove incomplete training publication")
            await self._reply(ctx, _('Could not publish scrim search. Contact staff.'))
            return
        await self._reply(ctx, _('Scrim search published.'))

    @scrims.command(name="list")
    async def scrims_list(self, ctx: commands.Context) -> None:
        """List the open scrims of this server."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrims = await self.config.guild(guild).scrims()
        open_scrims = sorted(
            (scrim for scrim in scrims.values() if scrim.get("status") == "open"),
            key=lambda item: int(item.get("start", 0)),
        )
        training_posts = await self._identity_call(self.training.list_posts, guild.id)
        if not open_scrims and not training_posts:
            await self._reply(ctx, _("There are no open scrims right now."))
            return
        lines: List[str] = []
        for scrim in open_scrims[:20]:
            lines.append(
                _("Legacy Scrim L-{id} · {side} → {looks} · {start}").format(
                    id=scrim.get("id", "?"),
                    side=scrim.get("side", {}).get("label", "?"),
                    looks=_side_kind_label(scrim.get("looks_for", "team")),
                    start=_fmt_relative(int(scrim.get("start", 0))),
                )
            )
        for post in training_posts[: max(0, 20 - len(lines))]:
            link = f"https://discord.com/channels/{guild.id}/{post['channel_id']}/{post['message_id']}" if post.get("message_id") else None
            label = _('New Scrim S-{id} · {start}').format(id=post["id"], start=_fmt_relative(post["start_at"]))
            lines.append(f"[{label}]({link})" if link else label)
        embed = discord.Embed(
            title=_("🎯 Open scrims ({count})").format(count=len(open_scrims) + len(training_posts)),
            description="\n".join(lines),
            colour=COLOR_TEAM,
        )
        await self._reply(ctx, embed=embed)

    @scrims.command(name="info")
    @app_commands.rename(scrim_id="id")
    @app_commands.describe(scrim_id="Legacy Scrim ID, for example L-1.")
    async def scrims_info(self, ctx: commands.Context, scrim_id: str) -> None:
        """Show a legacy Scrim using its L-ID."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrim_id = await self._legacy_publication_id(ctx, scrim_id)
        if scrim_id is None:
            return
        scrim = await self._get_scrim(guild, scrim_id)
        if scrim is None:
            await self._reply(ctx, _("That scrim does not exist."))
            return
        await self._reply(ctx, embed=self._scrim_embed(guild, scrim))

    @scrims.command(name="join")
    @app_commands.rename(scrim_id="id", side="lado", role="rol")
    @app_commands.describe(
        scrim_id="Legacy Scrim ID, for example L-1.",
        side="Lado al que te apuntas: Mi lado o Rival.",
        role="Tu rol (Top, Jungla, Mid, ADC o Support).",
    )
    @app_commands.choices(
        side=[
            app_commands.Choice(name="Mi lado", value="side"),
            app_commands.Choice(name="Rival", value="rival"),
        ],
        role=[
            app_commands.Choice(name="Top", value="top"),
            app_commands.Choice(name="Jungla", value="jungle"),
            app_commands.Choice(name="Mid", value="mid"),
            app_commands.Choice(name="ADC", value="adc"),
            app_commands.Choice(name="Support", value="support"),
        ],
    )
    async def scrims_join(
        self, ctx: commands.Context, scrim_id: str, side: Optional[str] = None, role: Optional[str] = None
    ) -> None:
        """Join a side of a mix or open scrim with your role."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrim_id = await self._legacy_publication_id(ctx, scrim_id)
        if scrim_id is None:
            return
        if side is not None and role is not None:
            await ctx.defer(ephemeral=True)
            ok, message = await self.apply_join(guild, scrim_id, ctx.author, side, role)
            await self._reply(ctx, message)
            return
        scrim = await self._get_scrim(guild, scrim_id)
        if scrim is None:
            await self._reply(ctx, _("That scrim does not exist."))
            return
        if scrim.get("status") != "open":
            await self._reply(ctx, _("That scrim is not open."))
            return
        slots = joinable_slots(scrim)
        if not slots:
            if (scrim.get("side") or {}).get("kind") == "team" and scrim.get("looks_for") == "team":
                await self._reply(ctx, _("This scrim is looking for a team: a captain has to accept it."))
                return
            await self._reply(ctx, _("The scrim is full."))
            return
        await self._reply(ctx, view=SlotView(self, scrim_id, slots), keep=True)

    @scrims.command(name="leave")
    @app_commands.rename(scrim_id="id")
    @app_commands.describe(scrim_id="Legacy Scrim ID, for example L-1.")
    async def scrims_leave(self, ctx: commands.Context, scrim_id: str) -> None:
        """Leave the opponent side of a scrim."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrim_id = await self._legacy_publication_id(ctx, scrim_id)
        if scrim_id is None:
            return
        await ctx.defer(ephemeral=True)
        ok, message = await self.apply_leave(guild, scrim_id, ctx.author)
        await self._reply(ctx, message)

    @scrims.command(name="close")
    @app_commands.rename(scrim_id="id", score="marcador")
    @app_commands.describe(scrim_id="Legacy Scrim ID, for example L-1.", score="Legacy score, for example 2-1.")
    async def scrims_close(self, ctx: commands.Context, scrim_id: str, score: str) -> None:
        """Close a scrim with its score."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrim_id = await self._legacy_publication_id(ctx, scrim_id)
        if scrim_id is None:
            return
        await ctx.defer(ephemeral=True)
        ok, message = await self.apply_close(guild, scrim_id, score, ctx.author)
        await self._reply(ctx, message)

    @scrims.command(name="cancel")
    @app_commands.rename(scrim_id="id")
    @app_commands.describe(scrim_id="Legacy Scrim ID, for example L-1.")
    async def scrims_cancel(self, ctx: commands.Context, scrim_id: str) -> None:
        """Cancel a scrim you posted."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrim_id = await self._legacy_publication_id(ctx, scrim_id)
        if scrim_id is None:
            return
        await ctx.defer(ephemeral=True)
        ok, message = await self.apply_cancel(guild, scrim_id, ctx.author)
        await self._reply(ctx, message)

    @scrims.command(name="photo")
    @app_commands.rename(scrim_id="id", game="partida", url="enlace")
    @app_commands.describe(
        scrim_id="Legacy Scrim ID, for example L-1.",
        game="Game number.",
        url="Image link. In prefix you can attach the image instead.",
    )
    async def scrims_photo(
        self, ctx: commands.Context, scrim_id: str, game: int, url: Optional[str] = None
    ) -> None:
        """Attach an optional screenshot to a game."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        scrim_id = await self._legacy_publication_id(ctx, scrim_id)
        if scrim_id is None:
            return
        await ctx.defer(ephemeral=True)
        scrim = await self._get_scrim(guild, scrim_id)
        if scrim is None:
            await self._reply(ctx, _("That scrim does not exist."))
            return
        if not await self.can_manage(guild, ctx.author, scrim):
            await self._reply(ctx, _("Only the participants or the staff can add photos."))
            return
        if game < 1 or game > 9:
            await self._reply(ctx, _("The game must be between 1 and 9."))
            return

        attachment = None
        if ctx.message is not None and getattr(ctx.message, "attachments", None):
            attachment = ctx.message.attachments[0]
        if attachment is None:
            link = _clean(url or "")
            if not link.startswith(("http://", "https://")):
                await self._reply(
                    ctx,
                    _("Attach the image in prefix or pass an `https://` link with `{cmd}`.").format(
                        cmd=_scrims_path(ctx, "photo")
                    ),
                )
                return
        else:
            link = ""

        thread = guild.get_thread(int(scrim["thread_id"])) if scrim.get("thread_id") else None
        if thread is None or thread.type != discord.ChannelType.private_thread:
            await self._reply(ctx, _("No private scrim thread is available. Contact staff before uploading a screenshot."))
            return
        target = thread

        embed = discord.Embed(colour=COLOR_TEAM)
        embed.set_footer(text=_("Scrim #{id} · Game {game}").format(id=scrim_id, game=game))
        try:
            if attachment is not None:
                file = await attachment.to_file()
                embed.set_image(url="attachment://{name}".format(name=file.filename))
                posted = await target.send(embed=embed, file=file)
            else:
                embed.set_image(url=link)
                posted = await target.send(embed=embed)
        except discord.HTTPException:
            await self._reply(ctx, _("I could not post the image."))
            return

        fresh = None
        async with self._locks[guild.id]:
            scrims = await self.config.guild(guild).scrims()
            current = scrims.get(str(scrim_id))
            if current is not None:
                photos = [p for p in current.get("photos", []) if p.get("game") != game]
                photos.append(
                    {
                        "game": game,
                        "channel_id": posted.channel.id,
                        "message_id": posted.id,
                        "url": posted.attachments[0].url if posted.attachments else link,
                    }
                )
                current["photos"] = sorted(photos, key=lambda p: int(p.get("game", 0)))
                await self.config.guild(guild).scrims.set(scrims)
                fresh = current
        if fresh is None:
            fresh = scrim
        await self._refresh_board(guild, fresh)
        await self._reply(ctx, _("✅ Screenshot saved for game {game}.").format(game=game))

    @scrims.command(name="timezone")
    @app_commands.rename(tz="zona")
    @app_commands.describe(tz="Zona horaria IANA, p. ej. Europe/Madrid o America/Buenos_Aires.")
    async def scrims_timezone(self, ctx: commands.Context, tz: Optional[str] = None) -> None:
        """Set the timezone for interpreting scrim times."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        member = ctx.author
        if not (
            member.guild_permissions.manage_guild
            or await self.bot.is_mod(member)
            or await self.bot.is_admin(member)
        ):
            await self._reply(ctx, _("Only admins can change the timezone."))
            return
        if tz is None:
            current = await self.config.guild(guild).timezone()
            await self._reply(ctx, _("The timezone is `{tz}`.").format(tz=current))
            return
        try:
            ZoneInfo(tz)
        except Exception:
            await self._reply(ctx, _("That timezone is not valid. Use an IANA name like `Europe/Madrid`."))
            return
        await self.config.guild(guild).timezone.set(tz)
        await self._reply(ctx, _("✅ Timezone set to `{tz}`.").format(tz=tz))

    # -------------------------------------------------------------------- team

    @scrims.group(name="team")
    async def scrims_team(self, ctx: commands.Context) -> None:
        """Manage scrim teams."""
        if ctx.invoked_subcommand is None:
            await self._reply(
                ctx,
                " · ".join(
                    _scrims_path(ctx, "team", part)
                    for part in ("create", "info", "list", "add", "remove", "leave", "transfer", "delete")
                ),
            )

    async def _create_team(self, guild, captain, name, tag, actor_id, staff=False):
        clean_name = _clean(name)
        if not 2 <= len(clean_name) <= MAX_TEAM_NAME:
            raise ValueError("The team name must be between 2 and 32 characters.")
        if captain.bot:
            raise ValueError("That user cannot be added to a team.")
        clean_tag = _clean(tag or "").replace(" ", "")[:MAX_TEAM_TAG].upper()
        async with self._locks[guild.id]:
            teams = await self.config.guild(guild).teams()
            if self._find_by_user(teams, captain.id) is not None:
                raise ValueError("This user already belongs to a team.")
            if self._find_by_name(teams, clean_name) is not None:
                raise ValueError("A team with this name already exists.")
            if clean_tag and self._find_by_tag(teams, clean_tag) is not None:
                raise ValueError("A team with this tag already exists.")
            team_id = await self.config.guild(guild).next_team_id()
            team = {"id": team_id, "name": clean_name, "tag": clean_tag, "captain_id": captain.id,
                    "members": {str(captain.id): "captain"}, "created_at": int(time.time()), "arencup_team_id": None}
            if staff:
                team["management_log"] = [{"actor_id": actor_id, "subject_id": captain.id, "action": "create", "at": int(time.time())}]
            teams[str(team_id)] = team
            await self.config.guild(guild).next_team_id.set(team_id + 1)
            await self.config.guild(guild).teams.set(teams)
            return team

    async def _delete_team(self, guild, team_id, actor_id, staff=False):
        async with self._locks[guild.id]:
            teams = await self.config.guild(guild).teams()
            team = teams.get(str(team_id))
            if team is None or (not staff and team.get("captain_id") != actor_id):
                raise ValueError("You are no longer the captain of this team.")
            for entry in team.get("management_log", []):
                detail = f"team={team_id}; action={entry.get('action')}; at={entry.get('at')}"
                await self._identity_call(self.moderation.record_action, guild.id, entry.get("actor_id"), "team_audit_archive", detail, entry.get("subject_id"))
            if staff:
                await self._identity_call(self.moderation.record_action, guild.id, actor_id, "team_delete_attempt", str(team_id))
            teams.pop(str(team_id))
            await self.config.guild(guild).teams.set(teams)
            return team

    @scrims_team.command(name="create")
    @app_commands.rename(name="nombre", tag="etiqueta")
    @app_commands.describe(
        name="Nombre del equipo (entre 2 y 32 caracteres).",
        tag="Etiqueta corta opcional para mostrar junto al nombre (máximo 8).",
    )
    async def scrims_team_create(self, ctx: commands.Context, name: str, tag: Optional[str] = None) -> None:
        """Create a team. You become its captain."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        try:
            team = await self._create_team(guild, ctx.author, name, tag, ctx.author.id)
        except ValueError as exc:
            await self._reply(ctx, _(str(exc)))
            return
        clean_name = team["name"]
        card = self._team_card(ctx, guild, team)

        await self._reply(
            ctx, _("✅ Team **{name}** created. You are the captain.").format(name=clean_name), embed=card
        )

    @scrims_team.command(name="info")
    @app_commands.rename(member="miembro")
    @app_commands.describe(member="Miembro del equipo a consultar. Si se omite, se muestra el tuyo.")
    async def scrims_team_info(self, ctx: commands.Context, member: Optional[discord.Member] = None) -> None:
        """Show a team and its roster."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        target = member or ctx.author
        teams = await self.config.guild(guild).teams()
        found = self._find_by_user(teams, target.id)
        if found is None:
            if member is None:
                await self._reply(
                    ctx,
                    _("You do not belong to any team. Create one with `{cmd}`.").format(
                        cmd=_command_path(ctx, "create")
                    ),
                )
            else:
                await self._reply(ctx, _("{member} does not belong to any team.").format(member=target.mention))
            return
        await self._reply(ctx, embed=self._team_card(ctx, guild, found[1]))

    @scrims_team.command(name="list")
    async def scrims_team_list(self, ctx: commands.Context) -> None:
        """List the teams of this server."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        teams = await self.config.guild(guild).teams()
        if not teams:
            await self._reply(
                ctx,
                _("This server has no teams yet. Create the first one with `{cmd}`.").format(
                    cmd=_command_path(ctx, "create")
                ),
            )
            return

        lines: List[str] = []
        ordered = sorted(teams.values(), key=lambda item: str(item.get("name", "")).casefold())
        for index, team in enumerate(ordered, start=1):
            captain_id = int(team.get("captain_id", 0))
            captain = guild.get_member(captain_id)
            who = captain.mention if captain else f"<@{captain_id}>"
            display = f"{team.get('name', '?')} [{team['tag']}]" if team.get("tag") else str(team.get("name", "?"))
            lines.append(
                _("{index}. **{name}** — {captain} · {count} members").format(
                    index=index,
                    name=display,
                    captain=who,
                    count=len(team.get("members", {})),
                )
            )

        body_lines: List[str] = []
        for line in lines:
            if len("\n".join(body_lines + [line])) > 3500:
                break
            body_lines.append(line)
        description = "\n".join(body_lines) or "—"
        if len(body_lines) < len(ordered):
            description += "\n" + _("… and {n} more.").format(n=len(ordered) - len(body_lines))
        embed = discord.Embed(
            title=_("📋 Teams ({count})").format(count=len(ordered)),
            description=description,
            colour=COLOR_TEAM,
        )
        embed.set_footer(text=_("Scrims LoL"))
        await self._reply(ctx, embed=embed)

    async def _change_team_roster(self, guild, team_id, actor_id, member, action, role="player", staff=False):
        if action not in ("add", "remove", "transfer") or role not in MEMBERSHIP_ROLES:
            raise ValueError("Invalid team action")
        if action == "add" and member.bot:
            raise ValueError("That user cannot be added to a team.")
        async with self._locks[guild.id]:
            teams = await self.config.guild(guild).teams()
            team = teams.get(str(team_id))
            if team is None:
                raise ValueError("This team no longer exists.")
            if not staff and team.get("captain_id") != actor_id:
                raise ValueError("Only the captain can manage this team.")
            members = team.setdefault("members", {})
            if action == "add":
                if self._find_by_user(teams, member.id) is not None:
                    raise ValueError("This user already belongs to a team.")
                if len(members) >= MAX_MEMBERS:
                    raise ValueError("The roster is full (15 members).")
                members[str(member.id)] = role
            elif str(member.id) not in members:
                raise ValueError("This member is not in this team.")
            elif action == "remove":
                if team.get("captain_id") == member.id:
                    raise ValueError("The captain cannot be removed. Transfer the captaincy first.")
                members.pop(str(member.id))
            else:
                old_captain = team.get("captain_id")
                if old_captain == member.id:
                    raise ValueError("That member is already the captain.")
                members[str(old_captain)] = "player"
                members[str(member.id)] = "captain"
                team["captain_id"] = member.id
            if staff:
                team.setdefault("management_log", []).append({"actor_id": actor_id, "subject_id": member.id, "action": action, "at": int(time.time())})
            await self.config.guild(guild).teams.set(teams)
            return team.get("name", "?")

    @scrims_team.command(name="staff")
    async def scrims_team_staff(self, ctx: commands.Context, action: str, team_id: Optional[int] = None,
                                member: Optional[discord.Member] = None, role: str = "player", confirm: bool = False,
                                tag: Optional[str] = None, *, name: Optional[str] = None) -> None:
        """Administrators: manage a team and its roster."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        if not (ctx.author.guild_permissions.manage_guild or await self.bot.is_admin(ctx.author)):
            await self._reply(ctx, _("Only admins can manage teams."))
            return
        action, role = action.casefold(), role.casefold()
        try:
            if action == "create" and member and name:
                await self._create_team(guild, member, name, tag, ctx.author.id, True)
            elif action == "delete" and team_id and confirm:
                await self._delete_team(guild, team_id, ctx.author.id, True)
            elif action in ("add", "remove", "transfer") and team_id and member:
                await self._change_team_roster(guild, team_id, ctx.author.id, member, action, role, True)
            else:
                raise ValueError("Invalid team action")
            await self._reply(ctx, _("Team updated."))
        except (ValueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, ValueError) else _("Could not update the team."))

    @scrims_team.command(name="add")
    @app_commands.rename(member="miembro", role="rol")
    @app_commands.describe(member="Usuario que se añade al equipo.", role="Titular o suplente.")
    @app_commands.choices(
        role=[
            app_commands.Choice(name="Titular", value="player"),
            app_commands.Choice(name="Suplente", value="sub"),
        ]
    )
    async def scrims_team_add(self, ctx: commands.Context, member: discord.Member, role: str = "player") -> None:
        """Add a member to your team (captain only)."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        found = await self._captain_team(ctx, guild)
        if found is None:
            return
        team_id, _team = found
        role = role.casefold()
        if role not in MEMBERSHIP_ROLES:
            await self._reply(ctx, _("Role must be `player` or `sub`."))
            return
        if member.bot:
            await self._reply(ctx, _("That user cannot be added to a team."))
            return

        try:
            await self._change_team_roster(guild, team_id, ctx.author.id, member, "add", role)
        except ValueError as exc:
            await self._reply(ctx, _(str(exc)))
            return

        await self._reply(
            ctx,
            _("✅ {member} joined the team as {role}.").format(member=member.mention, role=_role_label(role)),
        )

    @scrims_team.command(name="remove")
    @app_commands.rename(member="miembro")
    @app_commands.describe(member="Usuario que se elimina del equipo.")
    async def scrims_team_remove(self, ctx: commands.Context, member: discord.Member) -> None:
        """Remove a member from your team (captain only)."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        found = await self._captain_team(ctx, guild)
        if found is None:
            return
        team_id, _team = found

        try:
            await self._change_team_roster(guild, team_id, ctx.author.id, member, "remove")
        except ValueError as exc:
            await self._reply(ctx, _(str(exc)))
            return

        await self._reply(ctx, _("✅ {member} was removed from the team.").format(member=member.mention))

    @scrims_team.command(name="leave")
    async def scrims_team_leave(self, ctx: commands.Context) -> None:
        """Leave your team."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        async with self._locks[guild.id]:
            teams = await self.config.guild(guild).teams()
            found = self._find_by_user(teams, ctx.author.id)
            if found is None:
                await self._reply(
                    ctx,
                    _("You do not belong to any team. Create one with `{cmd}`.").format(
                        cmd=_command_path(ctx, "create")
                    ),
                )
                return
            team_id, team = found
            if team.get("captain_id") == ctx.author.id:
                await self._reply(ctx, _("You cannot leave a team you captain. Transfer the captaincy or delete the team."))
                return
            team.get("members", {}).pop(str(ctx.author.id), None)
            await self.config.guild(guild).teams.set(teams)
            name = team.get("name", "?")

        await self._reply(ctx, _("✅ You left the team **{name}**.").format(name=name))

    @scrims_team.command(name="transfer")
    @app_commands.rename(member="miembro")
    @app_commands.describe(member="Miembro que pasa a ser el nuevo capitán.")
    async def scrims_team_transfer(self, ctx: commands.Context, member: discord.Member) -> None:
        """Transfer the captaincy to another member."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        found = await self._captain_team(ctx, guild)
        if found is None:
            return
        team_id, _team = found

        try:
            name = await self._change_team_roster(guild, team_id, ctx.author.id, member, "transfer")
        except ValueError as exc:
            await self._reply(ctx, _(str(exc)))
            return

        await self._reply(
            ctx, _("✅ {member} is now the captain of **{name}**.").format(member=member.mention, name=name)
        )

    @scrims_team.command(name="delete")
    async def scrims_team_delete(self, ctx: commands.Context) -> None:
        """Delete your team (captain only)."""
        guild = await self._require_guild(ctx)
        if guild is None:
            return
        found = await self._captain_team(ctx, guild)
        if found is None:
            return
        team_id, team = found

        view = ConfirmView(ctx.author.id)
        embed = discord.Embed(
            title=_("Delete the team {name}?").format(name=team.get("name", "?")),
            description=_("Its {count} members lose the team. This cannot be undone.").format(
                count=len(team.get("members", {}))
            ),
            colour=COLOR_DANGER,
        )
        message = await self._reply(ctx, embed=embed, view=view, keep=True)
        if message is None:
            return
        await view.wait()
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            pass
        if not view.value:
            await self._reply(ctx, _("Cancelled."))
            return

        try:
            await self._delete_team(guild, team_id, ctx.author.id)
        except (ValueError, sqlite3.Error) as exc:
            await self._reply(ctx, _(str(exc)) if isinstance(exc, ValueError) else _("Could not update the team."))
            return

        await self._reply(ctx, _("✅ Team **{name}** deleted.").format(name=team.get("name", "?")))
