"""Discord views for inhouse setup, queues, ready checks and matches."""

import discord
from redbot.core.i18n import Translator

_ = Translator("Inhouses", __file__)
LANES = ("top", "jungle", "mid", "adc", "support")


class SetupModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, channel_id, owner_id):
        super().__init__(title=_("Create an inhouse queue"), timeout=300)
        self.cog, self.guild_id, self.channel_id, self.owner_id = cog, guild_id, channel_id, owner_id
        self.name_input = discord.ui.TextInput(label=_("Queue name"), max_length=80)
        self.timeout_input = discord.ui.TextInput(label="Tiempo para confirmar una partida", placeholder="Segundos para aceptar: 30–1800", default="120", max_length=4)
        self.test_input = discord.ui.TextInput(label=_("Test mode: yes or no"), default="no", max_length=3)
        for item in (self.name_input, self.timeout_input, self.test_input):
            self.add_item(item)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(_("This setup belongs to another user."), ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        try:
            seconds = int(self.timeout_input.value)
            test = self.test_input.value.casefold().strip()
            if not 30 <= seconds <= 1800 or test not in ("yes", "no", "sí", "si"):
                raise ValueError
        except ValueError:
            await interaction.response.send_message(_("Check the ready timeout and test mode."), ephemeral=True)
            return
        view = SetupConfirmView(self.cog, self.guild_id, self.channel_id, self.owner_id, self.name_input.value, seconds, test in ("yes", "sí", "si"))
        await interaction.response.send_message(view.summary(), view=view, ephemeral=True)


class SetupConfirmView(discord.ui.View):
    def __init__(self, cog, guild_id, channel_id, owner_id, name, seconds, test_mode):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.channel_id, self.owner_id = cog, guild_id, channel_id, owner_id
        self.name, self.seconds, self.test_mode = name, seconds, test_mode
        self.used = False
        self.allow_duo = self.allow_fill = self.allow_secondary = True
        self.confirm.label = _("Create queue")
        self._update_labels()

    def _update_labels(self):
        self.toggle_duo.label = "Desactivar dúos" if self.allow_duo else "Activar dúos"
        self.toggle_fill.label = "Desactivar Fill" if self.allow_fill else "Activar Fill"
        self.toggle_secondary.label = "Desactivar secundaria" if self.allow_secondary else "Activar secundaria"

    def summary(self):
        name = discord.utils.escape_markdown(self.name).replace('@', '@\u200b')
        active = lambda value: 'Activado' if value else 'Desactivado'
        return (f"**Resumen de la cola**\nNombre: {name}\nCanal: <#{self.channel_id}>\nTiempo para confirmar una partida: {self.seconds} segundos\n"
                f"MMR: Global · Dúos: {active(self.allow_duo)} · Fill: {active(self.allow_fill)} · Posición secundaria: {active(self.allow_secondary)}\n"
                f"Horario: Siempre disponible · Prueba: {active(self.test_mode)}\n"
                "Los jugadores dispondrán de ese tiempo para aceptar al formarse una partida. La cola permanece abierta hasta que se cierre o lo indique el horario. El MMR y el horario se pueden ajustar después de crearla.")

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(_("This setup belongs to another user."), ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Create queue", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        if self.used:
            await interaction.response.send_message("Esta confirmación ya se ha utilizado.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_setup_confirm(interaction, self.channel_id, self.name, self.seconds, self.test_mode, self.allow_duo, self.allow_fill, self.allow_secondary)

    @discord.ui.button(label="Desactivar dúos", style=discord.ButtonStyle.secondary)
    async def toggle_duo(self, interaction, button):
        self.allow_duo = not self.allow_duo
        self._update_labels()
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Desactivar Fill", style=discord.ButtonStyle.secondary)
    async def toggle_fill(self, interaction, button):
        self.allow_fill = not self.allow_fill
        self._update_labels()
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Desactivar secundaria", style=discord.ButtonStyle.secondary)
    async def toggle_secondary(self, interaction, button):
        self.allow_secondary = not self.allow_secondary
        self._update_labels()
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Creación cancelada.", view=None)


class SetupView(discord.ui.View):
    def __init__(self, cog, guild_id, channel_id, owner_id):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.channel_id, self.owner_id = cog, guild_id, channel_id, owner_id
        self.configure.label = _("Configure queue")

    @discord.ui.button(label="Configure queue", style=discord.ButtonStyle.primary)
    async def configure(self, interaction, button):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(_("This setup belongs to another user."), ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        await interaction.response.send_modal(SetupModal(self.cog, self.guild_id, self.channel_id, self.owner_id))


class PositionSelect(discord.ui.Select):
    def __init__(self, cog, secondary=False, allow_fill=True, enabled=True, selected=None):
        self.secondary = secondary
        options = [discord.SelectOption(label=lane.upper(), value=lane, emoji=cog.position_icon(lane), default=lane == selected) for lane in LANES]
        if secondary or allow_fill:
            options.append(discord.SelectOption(label=_("No secondary") if secondary else _("Any position"), value="none" if secondary else "fill", emoji=None if secondary else cog.position_icon("fill"), default=(selected is None if secondary else selected == 'fill')))
        super().__init__(placeholder=_("Secondary position") if secondary else _("Primary position"), options=options, row=1 if secondary else 0, disabled=not enabled)

    async def callback(self, interaction):
        if self.secondary:
            self.view.secondary = None if self.values[0] == "none" else self.values[0]
        else:
            self.view.primary = self.values[0]
        await interaction.response.defer()


class PreferenceView(discord.ui.View):
    def __init__(self, cog, queue_id, user_id, allow_fill=True, allow_secondary=True, current=None):
        super().__init__(timeout=180)
        self.cog, self.queue_id, self.user_id = cog, queue_id, user_id
        self.primary = (current['primary_lane'] or ('fill' if current['fill'] else None)) if current else None
        self.secondary = current['secondary_lane'] if current else None
        self.allow_fill = bool(current and current['fill'] and self.primary != 'fill')
        self.add_item(PositionSelect(cog, allow_fill=allow_fill, selected=self.primary))
        self.add_item(PositionSelect(cog, secondary=True, enabled=allow_secondary, selected=self.secondary))
        self.fill.label = _("Any position: on") if self.allow_fill else _("Any position: off")
        self.fill.disabled = not allow_fill
        self.submit.label = _("Save positions") if current else _("Join queue")

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False

    @discord.ui.button(label="Allow Fill: off", style=discord.ButtonStyle.secondary, row=2)
    async def fill(self, interaction, button):
        self.allow_fill = not self.allow_fill
        button.label = _("Any position: on") if self.allow_fill else _("Any position: off")
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Join queue", style=discord.ButtonStyle.success, row=2)
    async def submit(self, interaction, button):
        if not self.primary:
            await interaction.response.send_message(_("Choose a primary position."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_join_interaction(interaction, self.queue_id, None if self.primary == "fill" else self.primary, self.secondary, self.allow_fill or self.primary == "fill")
        self.stop()


class DuoSelect(discord.ui.UserSelect):
    def __init__(self, cog, queue_id):
        super().__init__(placeholder=_("Choose your duo"), min_values=1, max_values=1)
        self.cog, self.queue_id = cog, queue_id

    async def callback(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_invite_interaction(interaction, self.queue_id, self.values[0])


class DuoSelectView(discord.ui.View):
    def __init__(self, cog, queue_id, user_id):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.add_item(DuoSelect(cog, queue_id))

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False


class QueueView(discord.ui.View):
    def __init__(self, cog, enabled=True, allow_duo=True, scheduled=False, suspended=False):
        super().__init__(timeout=None)
        self.cog = cog
        self.join.label = _("Join queue") if enabled else (_("Queue suspended") if suspended else _("Outside scheduled hours") if scheduled else _("Queue closed"))
        self.leave.label = _("Leave queue")
        self.duo.label = _("Invite duo")
        self.disband.label = _("Leave duo")
        self.join.disabled = not enabled
        self.duo.disabled = not enabled or not allow_duo
        for lane in LANES:
            button = getattr(self, lane)
            button.disabled = not enabled
            button.emoji = cog.position_icon(lane)

    @discord.ui.button(label="TOP", style=discord.ButtonStyle.success, custom_id="inhouse:role:top", row=0)
    async def top(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_quick_join(interaction, "top")

    @discord.ui.button(label="JUNGLA", style=discord.ButtonStyle.success, custom_id="inhouse:role:jungle", row=0)
    async def jungle(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_quick_join(interaction, "jungle")

    @discord.ui.button(label="MID", style=discord.ButtonStyle.success, custom_id="inhouse:role:mid", row=0)
    async def mid(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_quick_join(interaction, "mid")

    @discord.ui.button(label="ADC", style=discord.ButtonStyle.success, custom_id="inhouse:role:adc", row=0)
    async def adc(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_quick_join(interaction, "adc")

    @discord.ui.button(label="SUPPORT", style=discord.ButtonStyle.success, custom_id="inhouse:role:support", row=0)
    async def support(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_quick_join(interaction, "support")

    @discord.ui.button(label="Join queue", style=discord.ButtonStyle.success, custom_id="inhouse:join", row=1)
    async def join(self, interaction, button):
        await self.cog.inhouse_preferences(interaction)

    @discord.ui.button(label="Leave queue", style=discord.ButtonStyle.danger, custom_id="inhouse:leave", row=1)
    async def leave(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_leave_interaction(interaction)

    @discord.ui.button(label="Invite duo", style=discord.ButtonStyle.secondary, custom_id="inhouse:duo", row=1)
    async def duo(self, interaction, button):
        await self.cog.inhouse_duo_panel(interaction)

    @discord.ui.button(label="Leave duo", style=discord.ButtonStyle.secondary, custom_id="inhouse:duo_disband", row=1)
    async def disband(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_disband_interaction(interaction)

    @discord.ui.button(label="Mi estado", style=discord.ButtonStyle.secondary, custom_id="inhouse:my_status", row=2)
    async def my_status(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_my_status(interaction)

    @discord.ui.button(label="Administrar", style=discord.ButtonStyle.secondary, custom_id="inhouse:manage", row=2)
    async def manage(self, interaction, button):
        await self.cog.inhouse_manage_panel(interaction)


class ReadyTimeoutModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, queue_id, user_id, ready_seconds, revision=None):
        super().__init__(title="Tiempo para confirmar una partida", timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.current = ready_seconds
        self.revision = revision
        self.seconds = discord.ui.TextInput(label="Tiempo para confirmar (30–1800 s)", default=str(ready_seconds), max_length=4)
        self.add_item(self.seconds)

    async def on_submit(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este ajuste pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        try:
            seconds = int(self.seconds.value)
            if not 30 <= seconds <= 1800:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("El tiempo para confirmar una partida debe estar entre 30 y 1800 segundos.", ephemeral=True)
            return
        view = QueueActionConfirmView(self.cog, self.guild_id, self.queue_id, self.user_id, 'timeout', seconds, self.current, self.revision)
        await interaction.response.send_message(f"¿Cambiar el tiempo para confirmar una partida a {seconds} segundos? Este tiempo no cierra la cola.", view=view, ephemeral=True)


class QueueActionConfirmView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id, action, desired, expected, revision=None):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.action, self.desired, self.expected, self.used = action, desired, expected, False
        self.revision = revision
        self.confirm.label = ("Confirmar apertura" if desired else "Confirmar cierre") if action == 'queue' else "Confirmar cambio"

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        if self.used:
            await interaction.response.send_message("Esta confirmación ya se ha utilizado.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_confirm_queue_action(interaction, self.queue_id, self.action, self.desired, self.expected, self.revision)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Acción cancelada.", view=None)


class ReadyTimeView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id, current, revision=None):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id, self.current = cog, guild_id, queue_id, user_id, current
        self.revision = revision

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este ajuste pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    async def choose(self, interaction, seconds):
        view = QueueActionConfirmView(self.cog, self.guild_id, self.queue_id, self.user_id, 'timeout', seconds, self.current, self.revision)
        await interaction.response.send_message(f"¿Cambiar el tiempo para confirmar una partida a {seconds} segundos? Este tiempo no cierra la cola.", view=view, ephemeral=True)

    @discord.ui.button(label="60 s", style=discord.ButtonStyle.secondary)
    async def sixty(self, interaction, button):
        await self.choose(interaction, 60)

    @discord.ui.button(label="90 s", style=discord.ButtonStyle.secondary)
    async def ninety(self, interaction, button):
        await self.choose(interaction, 90)

    @discord.ui.button(label="120 s", style=discord.ButtonStyle.secondary)
    async def one_twenty(self, interaction, button):
        await self.choose(interaction, 120)

    @discord.ui.button(label="180 s", style=discord.ButtonStyle.secondary)
    async def one_eighty(self, interaction, button):
        await self.choose(interaction, 180)

    @discord.ui.button(label="Personalizado", style=discord.ButtonStyle.primary)
    async def custom(self, interaction, button):
        await interaction.response.send_modal(ReadyTimeoutModal(self.cog, self.guild_id, self.queue_id, self.user_id, self.current, self.revision))


class QueueMmrModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, queue_id, user_id, minimum, maximum, revision=None):
        super().__init__(title="Límites de MMR", timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.revision = revision
        self.minimum = discord.ui.TextInput(label="MMR mínimo (vacío = sin límite)", required=False, default=str(minimum) if minimum is not None else "", max_length=5)
        self.maximum = discord.ui.TextInput(label="MMR máximo (vacío = sin límite)", required=False, default=str(maximum) if maximum is not None else "", max_length=5)
        self.add_item(self.minimum)
        self.add_item(self.maximum)

    async def on_submit(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este ajuste pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        try:
            values = [int(field.value.strip()) if field.value.strip() else None for field in (self.minimum, self.maximum)]
            if any(value is not None and not 0 <= value <= 99999 for value in values) or (None not in values and values[0] > values[1]):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Indica límites válidos entre 0 y 99999; el mínimo no puede superar al máximo.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "mmr_limits", tuple(values), self.revision)


class QueueScheduleModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, queue_id, user_id, schedule, revision=None):
        super().__init__(title="Horario de la cola", timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.revision = revision
        days = ",".join(str(day + 1) for day in range(7) if schedule and schedule["weekdays"] & (1 << day))
        def display(key):
            value = schedule[key] if schedule else None
            return f"{value // 60:02d}:{value % 60:02d}" if value is not None else ""
        self.days = discord.ui.TextInput(label="Días: 1=lunes … 7=domingo", default=days, required=False, max_length=13)
        self.start = discord.ui.TextInput(label="Inicio (HH:MM)", default=display("start_minute"), required=False, max_length=5)
        self.end = discord.ui.TextInput(label="Fin (HH:MM)", default=display("end_minute"), required=False, max_length=5)
        self.zone = discord.ui.TextInput(label="Zona horaria IANA (ej. Europe/Madrid)", default=schedule["timezone"] if schedule else "", required=False, max_length=80)
        for field in (self.days, self.start, self.end, self.zone):
            self.add_item(field)

    async def on_submit(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este ajuste pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        days, start, end, zone = (field.value.strip() for field in (self.days, self.start, self.end, self.zone))
        try:
            if not any((days, start, end, zone)):
                values = (None, None, None, None)
            else:
                weekdays = {int(day.strip()) for day in days.split(",")}
                if not weekdays or any(day < 1 or day > 7 for day in weekdays):
                    raise ValueError
                def minutes(value):
                    parts = value.split(":")
                    if len(parts) != 2 or not all(part.isdigit() for part in parts):
                        raise ValueError
                    hour, minute = map(int, parts)
                    if not 0 <= hour < 24 or not 0 <= minute < 60:
                        raise ValueError
                    return hour * 60 + minute
                values = (sum(1 << (day - 1) for day in weekdays), minutes(start), minutes(end), zone)
        except ValueError:
            await interaction.response.send_message("Indica días del 1 al 7, horas HH:MM y una zona IANA. Deja todo vacío para quitar el horario.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "schedule", values, self.revision)


class QueueRoleScopeSelect(discord.ui.Select):
    def __init__(self, cog):
        options = [discord.SelectOption(label="Toda la cola", value="queue")]
        options.extend(discord.SelectOption(label=lane.upper(), value=lane, emoji=cog.position_icon(lane)) for lane in LANES)
        super().__init__(placeholder="1. Selecciona dónde aplicar el requisito", options=options, row=0)

    async def callback(self, interaction):
        self.view.scope = self.values[0]
        await interaction.response.edit_message(content=self.view.description(), view=self.view)


class QueueRoleSelect(discord.ui.Select):
    def __init__(self, roles):
        options = [discord.SelectOption(label=role.name[:100] or str(role.id), value=str(role.id)) for role in roles]
        super().__init__(placeholder="2. Selecciona el rol requerido", options=options or [discord.SelectOption(label="No hay roles disponibles", value="none")], disabled=not options, row=1)

    async def callback(self, interaction):
        scope, role_id = self.view.scope, int(self.values[0])
        if scope is None:
            await interaction.response.send_message("Selecciona primero la cola o una posición.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.view.cog.inhouse_manage_action(interaction, self.view.queue_id, "role", (scope, role_id), self.view.revision)


class QueueRoleView(discord.ui.View):
    def __init__(self, cog, guild, queue_id, user_id, revision=None):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild.id, queue_id, user_id
        self.revision = revision
        self.roles = sorted((role for role in guild.roles if role.id != guild.id), key=lambda role: (role.name.casefold(), role.id))
        self.scope, self.page = None, 0
        self.add_item(QueueRoleScopeSelect(cog))
        self.role_select = QueueRoleSelect(self.roles[:25])
        self.add_item(self.role_select)
        self._update_pagination()

    def description(self):
        target = "toda la cola" if self.scope == "queue" else self.scope.upper() if self.scope else "sin seleccionar"
        return f"Destino: **{target}** · Roles {self.page + 1}/{max(1, (len(self.roles) + 24) // 25)}\nElige un rol o elimina el requisito del destino seleccionado."

    def _update_pagination(self):
        roles = self.roles[self.page * 25:(self.page + 1) * 25]
        self.role_select.options = [discord.SelectOption(label=role.name[:100] or str(role.id), value=str(role.id)) for role in roles] or [discord.SelectOption(label="No hay roles disponibles", value="none")]
        self.role_select.disabled = not roles
        self.role_previous.disabled = self.page == 0
        self.role_next.disabled = (self.page + 1) * 25 >= len(self.roles)

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este panel pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Roles anteriores", style=discord.ButtonStyle.secondary, row=2)
    async def role_previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        self._update_pagination()
        await interaction.response.edit_message(content=self.description(), view=self)

    @discord.ui.button(label="Más roles", style=discord.ButtonStyle.secondary, row=2)
    async def role_next(self, interaction, button):
        self.page = min(max(0, (len(self.roles) - 1) // 25), self.page + 1)
        self._update_pagination()
        await interaction.response.edit_message(content=self.description(), view=self)

    @discord.ui.button(label="Quitar requisito", style=discord.ButtonStyle.danger, row=2)
    async def role_clear(self, interaction, button):
        scope = self.scope
        if scope is None:
            await interaction.response.send_message("Selecciona primero la cola o una posición.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "role", (scope, None), self.revision)


class QueueLobbyInfoModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, queue_id, user_id, current, revision=None):
        super().__init__(title="Información del lobby", timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.revision = revision
        self.instructions = discord.ui.TextInput(label="Instrucciones (vacío para eliminar)", required=False, default=current, max_length=400)
        self.add_item(self.instructions)

    async def on_submit(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este ajuste pertenece a otro administrador.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "lobby_info", self.instructions.value, self.revision)


class QueueManageView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id, enabled, independent, test_mode=False, ready_seconds=120, allow_duo=True, allow_fill=True, allow_secondary=True, min_mmr=None, max_mmr=None, schedule=None, lobby_info="", suspended=False, revision=None):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.enabled, self.independent, self.test_mode = bool(enabled), bool(independent), bool(test_mode)
        self.ready_seconds = ready_seconds
        self.min_mmr, self.max_mmr = min_mmr, max_mmr
        self.schedule = schedule
        self.lobby_info = lobby_info
        self.suspended = bool(suspended)
        self.revision = revision
        self.toggle_suspend.label = "Reanudar cola" if self.suspended else "Suspender cola"
        self.allow_duo, self.allow_fill, self.allow_secondary = bool(allow_duo), bool(allow_fill), bool(allow_secondary)
        self.toggle_queue.label = "Cerrar cola" if self.enabled else "Abrir cola"
        self.toggle_scope.label = "Usar clasificación global" if self.independent else "Usar clasificación propia"
        self.toggle_test.label = "Desactivar modo de prueba" if self.test_mode else "Activar modo de prueba"
        self.toggle_duo.label = "Desactivar dúos" if self.allow_duo else "Activar dúos"
        self.toggle_fill.label = "Desactivar Fill" if self.allow_fill else "Activar Fill"
        self.toggle_secondary.label = "Desactivar multirrol" if self.allow_secondary else "Activar multirrol"

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este panel pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Cerrar cola", style=discord.ButtonStyle.secondary)
    async def toggle_queue(self, interaction, button):
        opening = not self.enabled
        text = (f"¿Quieres abrir la cola #{self.queue_id}? Los jugadores podrán apuntarse si el horario y la suspensión lo permiten. Tiempo para confirmar una partida: {self.ready_seconds} segundos."
                if opening else f"¿Quieres cerrar la cola #{self.queue_id}? No admitirá nuevas inscripciones. Los jugadores podrán salir; las partidas activas no se cancelarán. Las confirmaciones pendientes se cancelarán.")
        view = QueueActionConfirmView(self.cog, self.guild_id, self.queue_id, self.user_id, 'queue', opening, self.enabled, self.revision)
        await interaction.response.send_message(text, view=view, ephemeral=True)

    @discord.ui.button(label="Suspender cola", style=discord.ButtonStyle.secondary)
    async def toggle_suspend(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "suspend_queue", not self.suspended, self.revision)

    @discord.ui.button(label="Usar clasificación propia", style=discord.ButtonStyle.primary)
    async def toggle_scope(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "scope", not self.independent, self.revision)

    @discord.ui.button(label="Activar modo de prueba", style=discord.ButtonStyle.secondary)
    async def toggle_test(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "test", not self.test_mode, self.revision)

    @discord.ui.button(label="Cambiar tiempo de confirmación", style=discord.ButtonStyle.secondary)
    async def ready_timeout(self, interaction, button):
        view = ReadyTimeView(self.cog, self.guild_id, self.queue_id, self.user_id, self.ready_seconds, self.revision)
        await interaction.response.send_message(f"Tiempo para confirmar una partida: {self.ready_seconds} segundos. Cuando se forme una partida, los jugadores tendrán este tiempo para aceptar. No controla cuánto permanece abierta la cola.", view=view, ephemeral=True)

    @discord.ui.button(label="Límites de MMR", style=discord.ButtonStyle.secondary)
    async def mmr_limits(self, interaction, button):
        await interaction.response.send_modal(QueueMmrModal(self.cog, self.guild_id, self.queue_id, self.user_id, self.min_mmr, self.max_mmr, self.revision))

    @discord.ui.button(label="Horario", style=discord.ButtonStyle.secondary)
    async def queue_schedule(self, interaction, button):
        await interaction.response.send_modal(QueueScheduleModal(self.cog, self.guild_id, self.queue_id, self.user_id, self.schedule, self.revision))

    @discord.ui.button(label="Información del lobby", style=discord.ButtonStyle.secondary)
    async def lobby_instructions(self, interaction, button):
        await interaction.response.send_modal(QueueLobbyInfoModal(self.cog, self.guild_id, self.queue_id, self.user_id, self.lobby_info, self.revision))

    @discord.ui.button(label="Roles de Discord", style=discord.ButtonStyle.secondary)
    async def queue_roles(self, interaction, button):
        view = QueueRoleView(self.cog, interaction.guild, self.queue_id, self.user_id, self.revision)
        await interaction.response.send_message(view.description(), view=view, ephemeral=True)

    @discord.ui.button(label="Dúos", style=discord.ButtonStyle.secondary)
    async def toggle_duo(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "duo", not self.allow_duo, self.revision)

    @discord.ui.button(label="Fill", style=discord.ButtonStyle.secondary)
    async def toggle_fill(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "fill", not self.allow_fill, self.revision)

    @discord.ui.button(label="Multirrol", style=discord.ButtonStyle.secondary)
    async def toggle_secondary(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_manage_action(interaction, self.queue_id, "secondary", not self.allow_secondary, self.revision)

    @discord.ui.button(label="Retirar jugador", style=discord.ButtonStyle.danger)
    async def remove_player(self, interaction, button):
        await interaction.response.send_message(
            "Selecciona al jugador que quieres retirar de esta cola o de su confirmación pendiente.",
            view=QueueRemoveView(self.cog, self.guild_id, self.queue_id, self.user_id), ephemeral=True)

    @discord.ui.button(label="Actualizar panel", style=discord.ButtonStyle.secondary)
    async def refresh_settings(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_refresh_admin_panel(interaction, self.queue_id)

    @discord.ui.button(label="Eliminar cola", style=discord.ButtonStyle.danger)
    async def delete_queue(self, interaction, button):
        await self.cog.inhouse_delete_prompt_interaction(interaction, self.queue_id)


class QueueRemoveSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="Selecciona un jugador", min_values=1, max_values=1)

    async def callback(self, interaction):
        user_id = self.values[0].id
        view = QueueRemoveConfirmView(self.view.cog, self.view.guild_id, self.view.queue_id, self.view.user_id, user_id)
        await interaction.response.send_message(f"¿Retirar a <@{user_id}> de esta cola o de su confirmación pendiente? Las partidas iniciadas no se modifican.", view=view, ephemeral=True)
        self.view.stop()


class QueueRemoveView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id = cog, guild_id, queue_id, user_id
        self.add_item(QueueRemoveSelect())

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Este panel pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True


class QueueRemoveConfirmView(discord.ui.View):
    def __init__(self, cog, guild_id, queue_id, user_id, target_id):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.queue_id, self.user_id, self.target_id = cog, guild_id, queue_id, user_id, target_id
        self.used = False

    async def interaction_check(self, interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("Esta confirmación pertenece a otro administrador.", ephemeral=True)
            return False
        if not (interaction.user.guild_permissions.manage_guild or await self.cog.bot.is_admin(interaction.user)):
            await interaction.response.send_message("Ya no tienes permisos para administrar las colas.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirmar retirada", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.used:
            await interaction.response.send_message("Esta confirmación ya se ha utilizado.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.message:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                pass
        await self.cog.inhouse_remove_player_interaction(interaction, self.queue_id, self.target_id)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Retirada cancelada.", view=None)
        self.stop()


class DuoInviteView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.accept.label = _("Accept duo")
        self.decline.label = _("Decline duo")

    @discord.ui.button(label="Accept duo", style=discord.ButtonStyle.success, custom_id="inhouse:duo_accept")
    async def accept(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_duo_response(interaction, True)

    @discord.ui.button(label="Decline duo", style=discord.ButtonStyle.secondary, custom_id="inhouse:duo_decline")
    async def decline(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_duo_response(interaction, False)


class ReadyView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.ready.label = _("Ready")
        self.decline.label = _("Decline")

    @discord.ui.button(label="Ready", style=discord.ButtonStyle.success, custom_id="inhouse:ready")
    async def ready(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_ready_interaction(interaction, True)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger, custom_id="inhouse:reject")
    async def decline(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_ready_interaction(interaction, False)


class RankingView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.previous.label = _("Previous")
        self.next.label = _("Next")

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, custom_id="inhouse:ranking_previous")
    async def previous(self, interaction, button):
        await interaction.response.defer()
        await self.cog.inhouse_board_page(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, custom_id="inhouse:ranking_next")
    async def next(self, interaction, button):
        await interaction.response.defer()
        await self.cog.inhouse_board_page(interaction, 1)


class InhouseLobbyView(discord.ui.View):
    def __init__(self, cog, result_state="none"):
        super().__init__(timeout=None)
        self.cog = cog
        self.winner_a.label = _("Side A wins")
        self.winner_b.label = _("Side B wins")
        self.confirm.label = _("Confirm result")
        self.dispute.label = _("Dispute result")
        self.winner_a.disabled = result_state != "none"
        self.winner_b.disabled = result_state != "none"
        self.confirm.disabled = result_state != "pending"
        self.dispute.disabled = result_state != "pending"

    @discord.ui.button(label="Side A wins", style=discord.ButtonStyle.primary, custom_id="inhouse:result_a", row=0)
    async def winner_a(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_interaction(interaction, "a")

    @discord.ui.button(label="Side B wins", style=discord.ButtonStyle.primary, custom_id="inhouse:result_b", row=0)
    async def winner_b(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_interaction(interaction, "b")

    @discord.ui.button(label="Confirm result", style=discord.ButtonStyle.success, custom_id="inhouse:result_confirm", row=1)
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_decision(interaction, True)

    @discord.ui.button(label="Dispute result", style=discord.ButtonStyle.danger, custom_id="inhouse:result_dispute", row=1)
    async def dispute(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_decision(interaction, False)

    @discord.ui.button(label="Mi perfil", style=discord.ButtonStyle.secondary, custom_id="inhouse:lobby_profile", row=2)
    async def profile(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_lobby_shortcut(interaction, "profile")

    @discord.ui.button(label="Clasificación", style=discord.ButtonStyle.secondary, custom_id="inhouse:lobby_ranking", row=2)
    async def ranking(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_lobby_shortcut(interaction, "ranking")

    @discord.ui.button(label="Mi historial", style=discord.ButtonStyle.secondary, custom_id="inhouse:lobby_history", row=2)
    async def history(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_lobby_shortcut(interaction, "history")
