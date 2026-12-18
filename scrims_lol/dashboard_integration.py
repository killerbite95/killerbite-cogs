"""
Dashboard integration for ScrimsLoL.

El Dashboard (AAA3A) solo comprueba que el usuario este en el servidor:
cada pagina exige sus propios permisos con ``_dashboard_denied``.
"""
import typing
import sqlite3
import html
import logging
import re
import time
from functools import wraps
from urllib.parse import urlsplit

from redbot.core import commands
from redbot.core.bot import Red

log = logging.getLogger("red.killerbite-cogs.scrims_lol.dashboard")


def dashboard_page(*args, **kwargs):
    def decorator(func: typing.Callable):
        @wraps(func)
        async def localized(self, guild_id, **context):
            try:
                from redbot.core.i18n import set_contextual_locales_from_guild
                guild = self.bot.get_guild(guild_id)
                if guild:
                    await set_contextual_locales_from_guild(self.bot, guild)
            except ImportError:
                pass
            result = await func(self, guild_id, **context)
            return _localize_dashboard_response(result)
        localized_options = dict(kwargs)
        if "description" in localized_options:
            localized_options["description"] = _dashboard_label(localized_options["description"])
        localized.__dashboard_decorator_params__ = (args, localized_options)
        return localized
    return decorator


def _error(message: str) -> typing.Dict[str, typing.Any]:
    return {"status": 0, "web_content": {"source": '<div class="trini-tp-empty"><i class="fa fa-exclamation-triangle fa-3x"></i><p>{{ message|e }}</p></div>', "message": message}}


def _query(kwargs, key, default=None):
    extra = kwargs.get("extra_kwargs") or {}
    return kwargs.get(key, extra.get(key, default)) if isinstance(extra, dict) else kwargs.get(key, default)


_DASHBOARD_TRANSLATOR = None


def _draft_text(message):
    global _DASHBOARD_TRANSLATOR
    if _DASHBOARD_TRANSLATOR is None:
        from redbot.core.i18n import Translator
        _DASHBOARD_TRANSLATOR = Translator("ScrimsLoL", __file__)
    return _DASHBOARD_TRANSLATOR(message)


# Existing Dashboard pages predate the translation catalog. Convert their
# static Spanish labels to the same English message IDs used by the cog.
_DASHBOARD_LABELS = {
    "V": "W", "D": "L", "V /": "W /",
    "Equipos de scrims, capitanes y roster": "Scrim teams, captains and rosters", "Actividad de Scrims e Inhouses": "Scrim and Inhouse activity", "Clasificación competitiva": "Competitive leaderboard", "Perfil e historial competitivo": "Competitive profile and history", "Configuración de colas": "Queue settings", "Ámbitos y reglas de MMR": "MMR scopes and rules", "Partidas y resultados": "Games and results", "Suspensiones y registro": "Suspensions and audit log", "Identidades y conflictos": "Identities and conflicts", "Encuentros de entrenamiento": "Training encounters", "Recuperación de controles": "Control recovery",
    "Abrir": "Open", "Acción": "Action", "Actualizar clasificaciones": "Refresh leaderboards", "Anular": "Void", "Aplicar": "Apply", "Añadir": "Add", "Añadir alias": "Add alias", "Añadir cuenta": "Add account", "Cambiar Riot ID": "Change Riot ID", "Cambiar canal": "Change channel", "Cerrar y cancelar confirmaciones": "Close and cancel ready checks", "Cerrar y mantener confirmaciones": "Close and keep ready checks", "Cola no encontrada.": "Queue not found.", "Configuración no encontrada.": "Configuration not found.", "Configurar plazo": "Set timeout", "Configurar ámbito de cola": "Set queue scope", "Confirma la reconstrucción completa.": "Confirm the full rebuild.", "Confirmo la eliminación del equipo": "I confirm team deletion", "Confirmo la reconstrucción completa": "I confirm the full rebuild", "Consultar": "View", "Consultar historial": "View history", "Crear": "Create", "Crear equipo": "Create team", "Cuenta principal": "Primary account", "El jugador no pertenece al servidor.": "The player is not a member of this server.", "Eliminar equipo": "Delete team", "Escala": "Scale", "Etiqueta para crear": "Tag for new team", "Finalizar encuentro": "Finish encounter", "Gana A": "A wins", "Gana B": "B wins", "Guardar": "Save", "Guardar reglas": "Save rules", "ID de cola": "Queue ID", "ID de cola, reserva o canal": "Queue, reservation or channel ID", "ID de cuenta": "Account ID", "ID de encuentro": "Encounter ID", "ID de equipo": "Team ID", "ID de jugador o capitán": "Player or captain ID", "ID de partida": "Game ID", "ID de usuario o de suspensión": "User or suspension ID", "ID del canal": "Channel ID", "ID del jugador": "Player ID", "Indica el ID de la cola.": "Enter the queue ID.", "Indica el ID del recurso.": "Enter the resource ID.", "Indica el equipo y confirma su eliminación.": "Enter the team and confirm its deletion.", "Indica el equipo.": "Enter the team.", "Indica la cola y un canal de texto del servidor.": "Enter the queue and a server text channel.", "Indica un nombre y un canal de texto del servidor.": "Enter a name and a server text channel.", "K de posicionamiento": "Placement K", "MMR inicial": "Initial MMR", "Minutos (para suspender)": "Minutes (for suspensions)", "Modo de prueba": "Test mode", "Motivo": "Reason", "No puedes moderar a este miembro.": "You cannot moderate this member.", "No puedes modificar la identidad de este miembro.": "You cannot modify this member's identity.", "No se pudo actualizar el MMR.": "Could not update MMR.", "No se pudo actualizar el equipo; revisa sus miembros y el rol.": "Could not update the team; check its members and role.", "No se pudo actualizar el resultado.": "Could not update the result.", "No se pudo actualizar la cola.": "Could not update the queue.", "No se pudo actualizar la identidad; revisa el conflicto o los datos.": "Could not update the identity; check the conflict or data.", "No se pudo actualizar la moderación.": "Could not update moderation.", "No se pudo gestionar el encuentro.": "Could not manage the encounter.", "No se pudo recuperar el recurso; comprueba el estado y los permisos.": "Could not recover the resource; check its status and permissions.", "Nombre": "Name", "Nombre para crear": "Name for new team", "Partidas de posicionamiento": "Placement games", "Perfil o página inválidos.": "Invalid profile or page.", "Publicar clasificación": "Post leaderboard", "Página o ámbito inválido.": "Invalid page or scope.", "Reabrir encuentro": "Reopen encounter", "Reconstruir puntuaciones": "Rebuild ratings", "Recuperar": "Recover", "Restaurar cola": "Restore queue", "Restaurar confirmación": "Restore ready check", "Restaurar lobby": "Restore lobby", "Retirar": "Remove", "Retirar alias": "Remove alias", "Retirar cuenta": "Retire account", "Revocar": "Revoke", "Riot ID o alias": "Riot ID or alias", "Rol": "Role", "Segundos de confirmación": "Ready check seconds", "Servidor no encontrado.": "Server not found.", "Suplente": "Substitute", "Suspender": "Suspend", "Titular": "Starter", "Transferir capitanía": "Transfer captaincy", "Verificar puntuaciones": "Verify ratings", "Ámbito (0 = global)": "Scope (0 = global)", "Ámbito de clasificación (0 = global)": "Leaderboard scope (0 = global)", "Ámbito independiente": "Independent scope",
    "Abierta": "Open", "Acciones recientes": "Recent actions", "Anterior": "Previous", "Antes": "Before", "Cambio": "Change", "Cambios recientes": "Recent changes", "Canal": "Channel", "Capitan": "Captain", "Cargar configuración": "Load settings", "Clasificación · ámbito": "Leaderboard · scope", "Cola": "Queue", "Colas": "Queues", "Colas:": "Queues:", "Confirmación": "Ready check", "Cuentas": "Accounts", "D · racha": "L · streak", "Después": "After", "El ID de reserva aparece en el control de confirmación.": "The reservation ID appears in the ready check.", "Equipo": "Team", "Estado": "Status", "Gestionar plantilla": "Manage roster", "Gestión reciente": "Recent management", "Hasta": "Until", "Historial": "History", "Historial de nombres": "Name history", "Historial de suspensiones": "Suspension history", "Identidades de jugadores": "Player identities", "Inicio": "Start", "Jugador": "Player", "Las partidas antiguas de Red Config conservan su gestión en Discord.": "Legacy Red Config games remain manageable in Discord.", "Los Riot ID son declaraciones de la comunidad; no se verifica la titularidad.": "Riot IDs are community declarations; ownership is not verified.", "Los cambios afectan a las nuevas reservas.": "Changes apply to new reservations.", "Miembros": "Members", "Modalidad": "Mode", "Partida": "Game", "Partidas recientes": "Recent games", "Perfil ·": "Profile ·", "Publicación": "Post", "Página": "Page", "Racha": "Streak", "Recuperación": "Recovery", "Reglas competitivas": "Competitive rules", "Resolver o anular": "Resolve or void", "Resultado": "Result", "Scrims LoL · Actividad": "Scrims LoL · Activity", "Scrims LoL · Equipos": "Scrims LoL · Teams", "Siguiente": "Next", "Sin partidas competitivas.": "No competitive games.", "Suplentes": "Substitutes", "Suspensiones activas": "Active suspensions", "Titulares": "Starters", "Todavía no hay equipos.": "No teams yet.", "Usuario": "User", "equipos registrados. Los administradores pueden gestionar plantillas desde esta página.": "registered teams. Administrators can manage rosters from this page.", "· Partidas recientes:": "· Recent games:", "· Publicaciones:": "· Posts:", "· actor": "· actor", "· principal": "· primary", "· revocada": "· revoked", "· usuario": "· user", "Ámbito": "Scope",
    "Equipo actualizado.": "Team updated.", "Cola actualizada.": "Queue updated.", "Configuración guardada; algunos mensajes de Discord no se actualizaron.": "Settings saved; some Discord messages could not be updated.", "Verificación correcta.": "Verification succeeded.", "La verificación encontró diferencias.": "Verification found differences.", "Operación competitiva completada.": "Competitive operation completed.", "Resultado guardado; no se pudieron actualizar todos los mensajes de Discord.": "Result saved; some Discord messages could not be updated.", "Resultado actualizado.": "Result updated.", "Moderación actualizada.": "Moderation updated.", "Recuperación solicitada.": "Recovery requested.", "No tienes permisos para acceder a esta pagina.": "You do not have permission to access this page.",
}


def _dashboard_label(value):
    if not isinstance(value, str) or value not in _DASHBOARD_LABELS:
        return value
    try:
        return _draft_text(_DASHBOARD_LABELS[value])
    except ImportError:
        return value


def _localize_dashboard_response(response):
    if not isinstance(response, dict):
        return response
    for key in ("message", "error_message"):
        if key in response:
            response[key] = _dashboard_label(response[key])
    for notice in response.get("notifications", []):
        if isinstance(notice, dict) and "message" in notice:
            notice["message"] = _dashboard_label(notice["message"])
    content = response.get("web_content")
    if not isinstance(content, dict):
        return response
    if "message" in content:
        content["message"] = _dashboard_label(content["message"])
    source = content.get("source")
    if isinstance(source, str):
        parts = re.split(r"(<[^>]*>|\{\{.*?\}\}|\{%.*?%\})", source, flags=re.S)
        for index in range(0, len(parts), 2):
            part = parts[index]
            stripped = part.strip()
            translated = _dashboard_label(stripped)
            if translated != stripped:
                parts[index] = part.replace(stripped, html.escape(translated), 1)
        content["source"] = "".join(parts)
    form = content.get("form")
    try:
        fields = iter(form) if form is not None else ()
    except TypeError:
        fields = ()
    for field in fields:
        label = getattr(field, "label", None)
        if label is not None and hasattr(label, "text"):
            label.text = _dashboard_label(label.text)
        choices = getattr(field, "choices", None)
        if isinstance(choices, (list, tuple)):
            field.choices = [(choice[0], _dashboard_label(choice[1]), *choice[2:]) if isinstance(choice, (list, tuple)) and len(choice) >= 2 else choice for choice in choices]
    return response


class DashboardIntegration:
    bot: Red
    config: typing.Any

    @dashboard_page(name="nan_policy", description="Política de consumo de NaN", methods=("GET", "POST"), context_ids=["guild_id", "user_id"], is_owner=True)
    async def rpc_nan_policy(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error(_draft_text("Server not found."))
        user = kwargs.get("user")
        if getattr(user, "id", None) not in self.bot.owner_ids:
            return {"status": 1, "message": "Forbidden access.", "error_code": 403, "error_message": _draft_text("Only the bot owner can set the recognition consumption policy.")}
        import wtforms
        class PolicyForm(kwargs["Form"]):
            models = wtforms.StringField(_draft_text("Three model IDs, separated by commas"), default="qwen4-35b-a3b,gemma4,qwen3.6", validators=[wtforms.validators.InputRequired(), wtforms.validators.Length(max=302)])
            days = wtforms.IntegerField(_draft_text("Policy duration in days (0 disables)"), default=0, validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=0, max=30)])
            primary_limit = wtforms.IntegerField(_draft_text("Daily primary request limit"), default=0, validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=0, max=3000)])
            fallback_limit = wtforms.IntegerField(_draft_text("Daily paid fallback request limit"), default=0, validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=0, max=100)])
            other_models = wtforms.BooleanField(_draft_text("Authorize alternative models within these request limits"))
            billing_authorized = wtforms.BooleanField(_draft_text("Authorize potentially billable requests within these request limits"))
            submit = wtforms.SubmitField(_draft_text("Save settings"))
        form = PolicyForm()
        current = await self._identity_call(self.nan_store.owner_policy)
        if kwargs.get("method", "GET") == "GET" and current:
            form.models.data = ",".join(current["models"])
            form.primary_limit.data = current["primary_daily_limit"]
            form.fallback_limit.data = current["fallback_daily_limit"]
            form.other_models.data = bool(current["allow_other_models"])
            form.billing_authorized.data = bool(current["billing_authorized"])
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                until = int(time.time()) + form.days.data * 86400 if form.days.data else 0
                models = [value.strip() for value in form.models.data.split(",")]
                await self._identity_call(self.nan_store.configure_policy, user.id, models, until, form.fallback_limit.data > 0, form.fallback_limit.data, form.primary_limit.data, form.other_models.data, form.billing_authorized.data)
                self._nan_kick()
                return {"status": 0, "notifications": [{"message": _draft_text("Recognition policy saved."), "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error):
                return _error(_draft_text("Invalid recognition policy."))
        history = await self._identity_call(self.nan_store.policy_history, 20)
        usage = await self._identity_call(self.nan_store.usage)
        source = '<div class="trini-tp-settings"><h3>{{ title|e }}</h3><p>{{ note|e }}</p><p>{{ expires_label|e }}: {{ expires|e }}</p><p>{{ usage_label|e }}: {{ usage.primary_calls_reserved|e }} / {{ usage.fallback_calls_reserved|e }} · {{ usage.tokens.total_tokens|e }} {{ tokens_label|e }}</p><p>{{ ledger_label|e }}: {{ usage.call_ledger.calls|e }} / {{ usage.call_ledger.unknown|e }} / {{ usage.call_ledger.total_tokens|e }}</p>{{ form|safe }}<h4>{{ history_label|e }}</h4><ul>{% for event in history %}<li>{{ event.created_at|e }} · {{ event.owner_id|e }} · {{ event.models|e }} · {{ event.primary_daily_limit|e }} / {{ event.fallback_daily_limit|e }}</li>{% endfor %}</ul></div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "history": history, "usage": usage, "usage_label": _draft_text("Today: primary / fallback requests reserved"), "tokens_label": _draft_text("tokens reported in saved responses"), "ledger_label": _draft_text("Calls started / missing token usage / ledger tokens; charges may be unknown"), "history_label": _draft_text("Policy history"), "title": _draft_text("Recognition consumption policy"), "note": _draft_text("Limits reserve requests globally; they are not a credit or billing guarantee."), "expires_label": _draft_text("Current expiry (Unix UTC)"), "expires": current["allowed_until"] if current else 0}}

    @dashboard_page(name="nan", description="Reconocimiento de capturas", methods=("GET", "POST"), context_ids=["guild_id", "user_id"], optional_kwargs=["queue_id"])
    async def rpc_nan(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error(_draft_text("Server not found."))
        denied = await self._dashboard_denied(guild, kwargs)
        if denied:
            return denied
        from redbot.core.i18n import set_contextual_locales_from_guild
        await set_contextual_locales_from_guild(self.bot, guild)
        import wtforms
        class RecognitionForm(kwargs["Form"]):
            action = wtforms.SelectField(_draft_text("Action"), choices=[("settings", _draft_text("Save settings")), ("queue", _draft_text("Set queue")), ("retry", _draft_text("Retry recognition"))])
            enabled = wtforms.BooleanField(_draft_text("Enable recognition"))
            scrims = wtforms.BooleanField(_draft_text("Enable scrims"))
            inhouses = wtforms.BooleanField(_draft_text("Enable Inhouses"))
            auto_propose = wtforms.BooleanField(_draft_text("Automatically propose agreed results"))
            queue_id = wtforms.IntegerField(_draft_text("Queue ID"), validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            queue_enabled = wtforms.BooleanField(_draft_text("Enable this queue"))
            job_id = wtforms.IntegerField(_draft_text("Recognition job ID"), validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            submit = wtforms.SubmitField(_draft_text("Apply"))
        form = RecognitionForm()
        if kwargs.get("method", "GET") == "GET":
            settings = await self._identity_call(self.nan_store.guild_settings, guild_id)
            if settings:
                form.enabled.data, form.scrims.data, form.inhouses.data, form.auto_propose.data = bool(settings["enabled"]), bool(settings["scrims"]), bool(settings["inhouses"]), bool(settings["auto_propose"])
            if _query(kwargs, "queue_id"):
                try:
                    queue_id = int(_query(kwargs, "queue_id"))
                    form.queue_id.data = queue_id
                    form.queue_enabled.data = await self._identity_call(self.nan_store.queue_enabled, guild_id, queue_id)
                except (TypeError, ValueError, sqlite3.Error):
                    return _error(_draft_text("Queue not found."))
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                if form.action.data == "settings":
                    await self._identity_call(self.nan_store.configure_guild, guild_id, form.enabled.data, form.scrims.data, form.inhouses.data, form.auto_propose.data, kwargs["user"].id)
                elif form.action.data == "queue" and form.queue_id.data:
                    await self._identity_call(self.nan_store.configure_queue, guild_id, form.queue_id.data, form.queue_enabled.data, kwargs["user"].id)
                elif form.action.data == "retry" and form.job_id.data:
                    if not await self._identity_call(self.nan_store.retry, guild_id, form.job_id.data, kwargs["user"].id):
                        raise ValueError("Job unavailable")
                else:
                    raise ValueError("Invalid action")
                self._nan_kick()
                return {"status": 0, "notifications": [{"message": _draft_text("Recognition settings saved or retry scheduled."), "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error):
                return _error(_draft_text("Recognition settings could not be updated."))
        jobs = await self._identity_call(self.nan_store.recent_jobs, guild_id, 20)
        source = '<div class="trini-tp-settings"><h3>{{ title|e }}</h3><p>{{ note|e }}</p><form method="get"><label>{{ queue_label|e }} <input name="queue_id" type="number" min="1" value="{{ (form.queue_id.data or "")|e }}"></label><button type="submit">{{ load_label|e }}</button></form>{{ form|safe }}<h4>{{ jobs_label|e }}</h4><table class="table"><tr><th>ID</th><th>{{ game_label|e }}</th><th>{{ status_label|e }}</th><th>{{ attempts_label|e }}</th></tr>{% for job in jobs %}<tr><td>{{ job.id|e }}</td><td>{{ job.game_id|e }}</td><td>{{ job.status|e }}</td><td>{{ job.attempts|e }}</td></tr>{% endfor %}</table></div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "jobs": jobs, "title": _draft_text("Screenshot recognition"), "note": _draft_text("Only the bot owner controls the global consumption policy and token."), "queue_label": _draft_text("Queue ID"), "load_label": _draft_text("Load settings"), "jobs_label": _draft_text("Recent recognition jobs"), "game_label": _draft_text("Game"), "status_label": _draft_text("Status"), "attempts_label": _draft_text("Attempts")}}

    @dashboard_page(name="arencup", description="ArenCup Draft", methods=("GET", "POST"), context_ids=["guild_id", "user_id"], optional_kwargs=["queue_id"])
    async def rpc_arencup(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error(_draft_text("Server not found."))
        denied = await self._dashboard_denied(guild, kwargs)
        if denied:
            return denied
        from redbot.core.i18n import set_contextual_locales_from_guild
        await set_contextual_locales_from_guild(self.bot, guild)
        import wtforms
        class DraftForm(kwargs["Form"]):
            action = wtforms.SelectField(_draft_text("Action"), choices=[("settings", _draft_text("Save settings")), ("queue", _draft_text("Set queue")), ("recover", _draft_text("Retry draft"))])
            config_id = wtforms.StringField(_draft_text("Draft configuration ID"), validators=[wtforms.validators.Optional(), wtforms.validators.Length(max=100)])
            enabled = wtforms.BooleanField(_draft_text("Enable integration"))
            scrims = wtforms.BooleanField(_draft_text("Enable scrims"))
            inhouses = wtforms.BooleanField(_draft_text("Enable Inhouses"))
            queue_id = wtforms.IntegerField(_draft_text("Queue ID"), validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            queue_enabled = wtforms.BooleanField(_draft_text("Enable this queue"))
            game_id = wtforms.IntegerField(_draft_text("Game ID"), validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            submit = wtforms.SubmitField(_draft_text("Apply"))
        form = DraftForm()
        mapping = await self._identity_call(self.arencup_store.authorization, guild_id)
        settings = await self._identity_call(self.arencup_store.settings, guild_id)
        if kwargs.get("method", "GET") == "GET" and settings:
            form.config_id.data, form.enabled.data = settings["config_id"], bool(settings["enabled"])
            form.scrims.data, form.inhouses.data = bool(settings["scrims_enabled"]), bool(settings["inhouse_enabled"])
        if kwargs.get("method", "GET") == "GET" and _query(kwargs, "queue_id"):
            try:
                queue_id = int(_query(kwargs, "queue_id"))
                form.queue_id.data = queue_id
                form.queue_enabled.data = await self._identity_call(self.arencup_store.queue_enabled, guild_id, queue_id)
            except (TypeError, ValueError, sqlite3.Error):
                return _error(_draft_text("Queue not found."))
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                action = form.action.data
                if action == "settings":
                    if not mapping or not form.config_id.data:
                        raise ValueError("Missing owner authorization or config")
                    if form.enabled.data:
                        await self.arencup.enable(guild_id, mapping["organization_id"], form.config_id.data, True)
                    else:
                        await self._identity_call(self.arencup_store.configure, guild_id, mapping["organization_id"], form.config_id.data, False)
                    await self._identity_call(self.arencup_store.set_mode_enabled, guild_id, "scrim", form.scrims.data)
                    await self._identity_call(self.arencup_store.set_mode_enabled, guild_id, "inhouse", form.inhouses.data)
                elif action == "queue" and form.queue_id.data:
                    await self._identity_call(self.arencup_store.set_queue_enabled, guild_id, form.queue_id.data, form.queue_enabled.data)
                elif action == "recover" and form.game_id.data:
                    if not await self._identity_call(self.arencup_store.retry, guild_id, form.game_id.data):
                        raise ValueError("Draft unavailable")
                else:
                    raise ValueError("Invalid action")
                target = form.queue_id.data if action == "queue" else form.game_id.data if action == "recover" else ""
                await self._identity_call(self.moderation.record_action, guild_id, kwargs["user"].id, "arencup_" + action, str(target or ""))
                return {"status": 0, "notifications": [{"message": _draft_text("ArenCup settings saved or recovery scheduled."), "category": "success"}], "redirect_url": kwargs["request_url"]}
            except Exception:
                return _error(_draft_text("ArenCup action failed. Check authorization, token scope and the requested resource."))
        source = '<div class="trini-tp-settings"><h3>ArenCup Draft</h3><p>{{ organization_label|e }}: {{ organization|e }}</p><p>{{ owner_help|e }}</p>{{ form|safe }}</div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "organization": mapping["organization_id"] if mapping else "—", "organization_label": _draft_text("Authorized organization"), "owner_help": _draft_text("Only the bot owner can authorize an organization. Private draft links are available through Discord.")}}

    async def _dashboard_denied(self, guild, kwargs, *, mod: bool = False, strict: bool = False):
        """Devuelve la respuesta 403 o ``None`` si el usuario puede pasar."""
        user = kwargs.get("user")
        # Never trust a user_id supplied in arbitrary request kwargs. The
        # Dashboard must resolve the authenticated user into an object.
        user_id = getattr(user, "id", None)
        if user_id is not None and user_id in self.bot.owner_ids:
            return None
        member = guild.get_member(user_id) if (guild is not None and user_id is not None) else None
        allowed = False
        if member is not None:
            perms = member.guild_permissions
            if mod:
                allowed = await self.bot.is_mod(member)
            else:
                allowed = perms.administrator or await self.bot.is_admin(member) or (perms.manage_guild and not strict)
        if allowed:
            return None
        return {
            "status": 1,
            "message": "Forbidden access.",
            "error_code": 403,
            "error_message": "No tienes permisos para acceder a esta pagina.",
        }

    def _dashboard_register(self, dashboard_cog=None, *, source="setup") -> bool:
        """Register once per cog and Dashboard handler, retrying failed attempts."""
        stage = "lookup"
        try:
            if dashboard_cog is None:
                dashboard_cog = self.bot.get_cog("Dashboard")
            if dashboard_cog is None:
                return False
            stage = "handler"
            handler = dashboard_cog.rpc.third_parties_handler
            registered = getattr(self, "_dashboard_registered_handlers", ())
            if any(previous is handler for previous in registered):
                return True
            stage = "add_third_party"
            handler.add_third_party(self)
            self._dashboard_registered_handlers = (*registered, handler)
            return True
        except Exception as exc:
            # Exception messages, tracebacks and arbitrary attributes can contain secrets.
            exception_name = re.sub(r"[^A-Za-z0-9_.]", "?", type(exc).__name__)[:80]
            log.error("ScrimsLoL Dashboard registration failed (source=%s, stage=%s, exception=%s)",
                      "event" if source == "event" else "setup", stage, exception_name)
            return False

    @commands.Cog.listener()
    async def on_dashboard_cog_add(self, dashboard_cog: commands.Cog) -> None:
        self._dashboard_register(dashboard_cog, source="event")

    async def cog_load(self) -> None:
        # setup registers after add_cog; the listener handles Dashboard loading later.
        pass

    @dashboard_page(name=None, description="Resumen de Scrims e Inhouses", methods=("GET",), context_ids=["guild_id", "user_id"])
    async def rpc_home(self, guild_id: int, **kwargs):
        return await self.rpc_overview(guild_id, **kwargs)

    @dashboard_page(
        name="teams",
        description="Equipos de scrims, capitanes y roster",
        methods=("GET", "POST"),
        context_ids=["guild_id", "user_id"],
    )
    async def rpc_teams_page(self, guild_id: int, **kwargs) -> typing.Dict[str, typing.Any]:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied

        admin_denied = await self._dashboard_denied(guild, kwargs)
        form = None
        if not admin_denied:
            import wtforms
            class TeamForm(kwargs["Form"]):
                team_id = wtforms.IntegerField("ID de equipo", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
                user_id = wtforms.IntegerField("ID de jugador o capitán", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
                action = wtforms.SelectField("Acción", choices=[("create", "Crear equipo"), ("add", "Añadir"), ("remove", "Retirar"), ("transfer", "Transferir capitanía"), ("delete", "Eliminar equipo")])
                name = wtforms.StringField("Nombre para crear", validators=[wtforms.validators.Optional(), wtforms.validators.Length(max=32)])
                tag = wtforms.StringField("Etiqueta para crear", validators=[wtforms.validators.Optional(), wtforms.validators.Length(max=8)])
                role = wtforms.SelectField("Rol", choices=[("player", "Titular"), ("sub", "Suplente")])
                confirm = wtforms.BooleanField("Confirmo la eliminación del equipo")
                submit = wtforms.SubmitField("Aplicar")
            form = TeamForm()
            if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
                target = guild.get_member(form.user_id.data) if form.user_id.data else None
                if form.action.data != "delete" and target is None:
                    return _error("El jugador no pertenece al servidor.")
                try:
                    if form.action.data == "create":
                        await self._create_team(guild, target, form.name.data or "", form.tag.data, kwargs["user"].id, True)
                    elif form.action.data == "delete":
                        if not form.team_id.data or not form.confirm.data:
                            return _error("Indica el equipo y confirma su eliminación.")
                        await self._delete_team(guild, str(form.team_id.data), kwargs["user"].id, True)
                    else:
                        if not form.team_id.data:
                            return _error("Indica el equipo.")
                        await self._change_team_roster(guild, str(form.team_id.data), kwargs["user"].id, target, form.action.data, form.role.data, True)
                    return {"status": 0, "notifications": [{"message": "Equipo actualizado.", "category": "success"}], "redirect_url": kwargs["request_url"]}
                except (ValueError, sqlite3.Error):
                    return _error("No se pudo actualizar el equipo; revisa sus miembros y el rol.")
        elif kwargs.get("method") == "POST":
            return admin_denied

        def name_of(user_id) -> str:
            member = guild.get_member(int(user_id))
            return member.display_name if member else str(user_id)

        teams = await self.config.guild(guild).teams()
        rows = []
        for team in sorted(teams.values(), key=lambda item: str(item.get("name", "")).casefold()):
            members = team.get("members", {})
            rows.append({
                "id": team.get("id"),
                "name": team.get("name", ""),
                "tag": team.get("tag") or "",
                "captain": name_of(team.get("captain_id", 0)),
                "count": len(members),
                "players": ", ".join(name_of(uid) for uid, role in members.items() if role in ("player", "captain")),
                "subs": ", ".join(name_of(uid) for uid, role in members.items() if role == "sub"),
            })

        source = """
<div class="trini-tp-settings">
  <h3 class="trini-tp-title"><i class="fa fa-users"></i> Scrims LoL · Equipos</h3>
  <p class="trini-tp-subtitle">
    {{ teams|length }} equipos registrados. Los administradores pueden gestionar plantillas desde esta página.
  </p>
  {% if teams|length > 0 %}
  <div class="table-responsive"><table class="table trini-table trini-tp-table">
    <thead><tr><th>#</th><th>Equipo</th><th>Capitan</th><th>Miembros</th><th>Titulares</th><th>Suplentes</th></tr></thead>
    <tbody>{% for t in teams %}
      <tr>
        <td>{{ t.id|e }}</td>
        <td><strong>{{ t.name|e }}</strong>{% if t.tag %} <small class="opacity-7">[{{ t.tag|e }}]</small>{% endif %}</td>
        <td>{{ t.captain|e }}</td>
        <td>{{ t.count|e }}</td>
        <td>{{ (t.players or "—")|e }}</td>
        <td>{{ (t.subs or "—")|e }}</td>
      </tr>
    {% endfor %}</tbody></table></div>
  {% else %}<p class="text-sm opacity-6">Todavía no hay equipos.</p>{% endif %}
  {% if form %}<h4>Gestionar plantilla</h4>{{ form|safe }}{% endif %}
  {% if events %}<h4>Gestión reciente</h4><ul>{% for event in events %}<li>{{ event.action|e }} · {{ event.actor_id|e }} · {{ event.subject_id|e }}</li>{% endfor %}</ul>{% endif %}
</div>
"""
        events = [entry for team in teams.values() for entry in team.get("management_log", [])]
        events = sorted(events, key=lambda entry: entry.get("at", 0), reverse=True)[:50]
        return {"status": 0, "web_content": {"source": source, "teams": rows, "form": form, "events": events}}

    @dashboard_page(name="overview", description="Actividad de Scrims e Inhouses", methods=("GET",), context_ids=["guild_id", "user_id"])
    async def rpc_overview(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        queues = await self._identity_call(self.queues.list_queues, guild.id)
        matches = await self._identity_call(self.matches.recent_matches, guild.id, 30)
        active_matches = await self._identity_call(self.matches.active_count, guild.id)
        posts = await self._identity_call(self.training.list_posts, guild.id)
        source = '<div class="trini-tp-settings"><h3>Scrims LoL · Actividad</h3><p>Colas abiertas: {{ open_queues|e }} · Partidas activas: {{ active_matches|e }} · Publicaciones nuevas abiertas: {{ post_count|e }}</p><p>Colas totales: {{ queue_count|e }} · Partidas recientes: {{ match_count|e }}</p><p><a href="{{ base|e }}/scrims">Scrims</a> · <a href="{{ base|e }}/queues">Inhouses</a> · <a href="{{ base|e }}/leaderboard">Clasificación</a> · <a href="{{ base|e }}/recovery">Recuperación</a></p><p>Las partidas antiguas de Red Config conservan su gestión en Discord.</p></div>'
        path = urlsplit(kwargs.get("request_url", "")).path.rstrip("/")
        base = path.rsplit("/", 1)[0] if path.endswith("/overview") else path
        return {"status": 0, "web_content": {"source": source, "queue_count": len(queues), "open_queues": sum(bool(q.get("enabled")) for q in queues), "match_count": len(matches), "active_matches": active_matches, "post_count": len(posts), "base": base}}

    @dashboard_page(name="leaderboard", description="Clasificación competitiva", methods=("GET",), context_ids=["guild_id", "user_id"], optional_kwargs=["scope", "page"])
    async def rpc_leaderboard(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        try:
            scope = max(0, int(_query(kwargs, "scope", 0)))
            page = max(0, min(100000, int(_query(kwargs, "page", 0))))
        except (ValueError, TypeError):
            return _error("Página o ámbito inválido.")
        rows = await self._identity_call(self.ratings.leaderboard, guild.id, scope, 21, page * 20)
        has_next = len(rows) > 20
        path = urlsplit(kwargs.get("request_url", "")).path.rstrip("/")
        profile_path = path.rsplit("/", 1)[0] + "/profile" if "/" in path else "profile"
        source = '<div class="trini-tp-settings"><h3>Clasificación · ámbito {{ scope|e }}</h3><table class="table"><thead><tr><th>Jugador</th><th>MMR</th><th>V</th><th>D</th><th>Racha</th></tr></thead><tbody>{% for r in rows %}<tr><td><a href="{{ profile_path|e }}?player={{ r.user_id|e }}&amp;scope={{ scope|e }}">{{ r.user_id|e }}</a></td><td>{{ r.rating|round(1)|e }}</td><td>{{ r.wins|e }}</td><td>{{ r.losses|e }}</td><td>{{ r.streak|e }}</td></tr>{% endfor %}</tbody></table><p>{% if page > 0 %}<a href="?scope={{ scope|e }}&amp;page={{ (page-1)|e }}">Anterior</a> · {% endif %}Página {{ (page + 1)|e }}{% if has_next %} · <a href="?scope={{ scope|e }}&amp;page={{ (page+1)|e }}">Siguiente</a>{% endif %}</p></div>'
        return {"status": 0, "web_content": {"source": source, "rows": rows[:20], "scope": scope, "page": page, "has_next": has_next, "profile_path": profile_path}}

    @dashboard_page(name="profile", description="Perfil e historial competitivo", methods=("GET",), context_ids=["guild_id", "user_id"], optional_kwargs=["player", "scope", "page"])
    async def rpc_profile(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        try:
            user_id = int(_query(kwargs, "player", 0))
            scope = max(0, int(_query(kwargs, "scope", 0)))
            page = max(0, min(100000, int(_query(kwargs, "page", 0))))
        except (ValueError, TypeError):
            return _error("Perfil o página inválidos.")
        if not guild.get_member(user_id):
            return _error("El jugador no pertenece al servidor.")
        profile = await self._identity_call(self.ratings.profile, guild.id, user_id, scope, page)
        if profile:
            profile = {key: profile[key] for key in ("rating", "games", "wins", "losses", "streak", "history")}
            profile["history"] = [{key: row[key] for key in ("game_id", "before", "delta", "after")} for row in profile["history"]]
        source = '<div class="trini-tp-settings"><h3>Perfil · {{ user_id|e }}</h3>{% if profile %}<p>{{ profile.rating|round(1)|e }} MMR · {{ profile.wins|e }} V / {{ profile.losses|e }} D · racha {{ profile.streak|e }}</p><table class="table"><tr><th>Partida</th><th>Antes</th><th>Cambio</th><th>Después</th></tr>{% for r in profile.history %}<tr><td>{{ r.game_id|e }}</td><td>{{ r.before|round(1)|e }}</td><td>{{ r.delta|round(1)|e }}</td><td>{{ r.after|round(1)|e }}</td></tr>{% endfor %}</table><p>{% if page > 0 %}<a href="?player={{ user_id|e }}&amp;scope={{ scope|e }}&amp;page={{ (page-1)|e }}">Anterior</a> · {% endif %}Página {{ (page+1)|e }}{% if (page+1)*10 < profile.games %} · <a href="?player={{ user_id|e }}&amp;scope={{ scope|e }}&amp;page={{ (page+1)|e }}">Siguiente</a>{% endif %}</p>{% else %}<p>Sin partidas competitivas.</p>{% endif %}</div>'
        summary = await self._identity_call(self.matches.player_stats_summary, guild.id, user_id, "inhouse")
        source = source[:-6] + '<h4>{{ stats_title|e }}</h4><p>{{ stats.games_with_kda|e }} {{ games_label|e }} · K/D/A {{ stats.kills|e }}/{{ stats.deaths|e }}/{{ stats.assists|e }} · CS {{ stats.cs|e }} ({{ stats.cs_games|e }}) · {{ gold_label|e }} {{ stats.gold|e }} ({{ stats.gold_games|e }})</p></div>'
        return {"status": 0, "web_content": {"source": source, "profile": profile, "user_id": user_id, "scope": scope, "page": page, "stats": summary, "stats_title": _draft_text("Available statistics · all Inhouses"), "games_label": _draft_text("games with K/D/A"), "gold_label": _draft_text("Gold")}}

    @dashboard_page(name="queues", description="Configuración de colas", methods=("GET", "POST"), context_ids=["guild_id", "user_id"], optional_kwargs=["queue_id"])
    async def rpc_queues(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs)
        if denied:
            return denied
        import discord
        import wtforms
        class QueueForm(kwargs["Form"]):
            action = wtforms.SelectField("Acción", choices=[("create", "Crear"), ("move", "Cambiar canal"), ("open", "Abrir"), ("close", "Cerrar y cancelar confirmaciones"), ("close_keep", "Cerrar y mantener confirmaciones"), ("timeout", "Configurar plazo")])
            queue_id = wtforms.IntegerField("ID de cola", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            name = wtforms.StringField("Nombre", validators=[wtforms.validators.Optional(), wtforms.validators.Length(max=80)])
            channel_id = wtforms.IntegerField("ID del canal", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            seconds = wtforms.IntegerField("Segundos de confirmación", default=120, validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=30, max=1800)])
            test = wtforms.BooleanField("Modo de prueba")
            submit = wtforms.SubmitField("Aplicar")
        form = QueueForm()
        if kwargs.get("method", "GET") == "GET" and _query(kwargs, "queue_id"):
            try:
                selected = await self._identity_call(self.queues.get_queue, guild.id, int(_query(kwargs, "queue_id")))
                form.queue_id.data, form.name.data, form.channel_id.data = selected["id"], selected["name"], selected["channel_id"]
                form.seconds.data, form.test.data = selected["ready_seconds"], bool(selected["test_mode"])
            except (ValueError, sqlite3.Error):
                return _error("Cola no encontrada.")
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                actor = kwargs["user"].id
                if form.action.data == "create":
                    channel = guild.get_channel(form.channel_id.data) if form.channel_id.data else None
                    if not isinstance(channel, discord.TextChannel) or not (form.name.data or "").strip():
                        return _error("Indica un nombre y un canal de texto del servidor.")
                    await self._inhouse_create_queue(guild, channel, form.name.data, form.seconds.data, form.test.data, actor)
                elif form.action.data == "move":
                    channel = guild.get_channel(form.channel_id.data) if form.channel_id.data else None
                    if not form.queue_id.data or not isinstance(channel, discord.TextChannel):
                        return _error("Indica la cola y un canal de texto del servidor.")
                    await self._inhouse_move_queue(guild, form.queue_id.data, channel, actor)
                else:
                    if not form.queue_id.data:
                        return _error("Indica el ID de la cola.")
                    enabled = None if form.action.data == "timeout" else form.action.data == "open"
                    seconds = form.seconds.data if form.action.data == "timeout" else None
                    failures = await self._inhouse_configure_queue(guild, form.queue_id.data, enabled, seconds, form.action.data != "close_keep", actor)
                    if failures:
                        return {"status": 0, "notifications": [{"message": "Configuración guardada; algunos mensajes de Discord no se actualizaron.", "category": "warning"}], "redirect_url": kwargs["request_url"]}
                return {"status": 0, "notifications": [{"message": "Cola actualizada.", "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error, discord.HTTPException):
                return _error("No se pudo actualizar la cola.")
        rows = await self._identity_call(self.queues.list_queues, guild.id)
        reservations = await self._identity_call(self.queues.pending_for_guild, guild.id)
        source = '<div class="trini-tp-settings"><h3>Colas</h3><div class="table-responsive"><table class="table"><tr><th>ID</th><th>Nombre</th><th>Canal</th><th>Abierta</th><th>Confirmación</th></tr>{% for q in rows %}<tr><td><a href="?queue_id={{ q.id|e }}">{{ q.id|e }}</a></td><td>{{ q.name|e }}</td><td>{{ q.channel_id|e }}</td><td>{% if q.enabled %}Sí{% else %}No{% endif %}</td><td>{{ q.ready_seconds|e }} s</td></tr>{% endfor %}</table></div><h4>Confirmaciones pendientes</h4><div class="table-responsive"><table class="table"><tr><th>Reserva</th><th>Cola</th><th>Caducidad</th></tr>{% for r in reservations %}<tr><td>{{ r.id|e }}</td><td>{{ r.queue_id|e }}</td><td>{{ r.expires_at|e }}</td></tr>{% endfor %}</table></div>{{ form|safe }}</div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "rows": rows, "reservations": reservations}}

    @dashboard_page(name="rating", description="Ámbitos y reglas de MMR", methods=("GET", "POST"), context_ids=["guild_id", "user_id"], optional_kwargs=["scope", "queue_id"])
    async def rpc_rating(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs)
        if denied:
            return denied
        import wtforms
        class RatingForm(kwargs["Form"]):
            action = wtforms.SelectField("Acción", choices=[("rules", "Guardar reglas"), ("scope", "Configurar ámbito de cola"), ("verify", "Verificar puntuaciones"), ("repair", "Reconstruir puntuaciones")])
            scope = wtforms.IntegerField("Ámbito (0 = global)", default=0, validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=0)])
            queue_id = wtforms.IntegerField("ID de cola", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            independent = wtforms.BooleanField("Ámbito independiente")
            initial = wtforms.FloatField("MMR inicial", default=1000, validators=[wtforms.validators.InputRequired()])
            k = wtforms.FloatField("K", default=32, validators=[wtforms.validators.InputRequired()])
            placement_k = wtforms.FloatField("K de posicionamiento", default=64, validators=[wtforms.validators.InputRequired()])
            placement_games = wtforms.IntegerField("Partidas de posicionamiento", default=10, validators=[wtforms.validators.InputRequired()])
            scale = wtforms.FloatField("Escala", default=400, validators=[wtforms.validators.InputRequired()])
            confirm = wtforms.BooleanField("Confirmo la reconstrucción completa")
            submit = wtforms.SubmitField("Guardar")
        form = RatingForm()
        if kwargs.get("method", "GET") == "GET":
            try:
                scope = max(0, int(_query(kwargs, "scope", 0)))
                queue_id = int(_query(kwargs, "queue_id")) if _query(kwargs, "queue_id") else None
                settings = await self._identity_call(self.ratings.current_settings, guild.id, scope, queue_id)
                for key in ("scope", "queue_id", "independent", "initial", "k", "placement_k", "placement_games", "scale"):
                    getattr(form, key).data = settings[key]
            except (ValueError, TypeError, sqlite3.Error):
                return _error("Configuración no encontrada.")
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                actor = kwargs["user"].id
                if form.action.data == "scope":
                    if not form.queue_id.data:
                        return _error("Indica el ID de la cola.")
                    await self._identity_call(self.ratings.set_queue_scope, guild.id, form.queue_id.data, form.independent.data, actor)
                    if not await self._refresh_inhouse_queue(guild, form.queue_id.data):
                        return {"status": 0, "notifications": [{"message": "Configuración guardada; algunos mensajes de Discord no se actualizaron.", "category": "warning"}], "redirect_url": kwargs["request_url"]}
                elif form.action.data == "rules":
                    await self._identity_call(self.ratings.configure, guild.id, form.scope.data, form.initial.data, form.k.data, form.placement_k.data, form.placement_games.data, form.scale.data, actor)
                elif form.action.data == "verify":
                    valid = await self._identity_call(self.ratings.verify_scope, guild.id, form.scope.data)
                    await self._identity_call(self.moderation.record_action, guild.id, actor, "rating_verify", form.scope.data)
                    return {"status": 0, "notifications": [{"message": "Verificación correcta." if valid else "La verificación encontró diferencias.", "category": "success" if valid else "error"}], "redirect_url": kwargs["request_url"]}
                else:
                    if not form.confirm.data:
                        return _error("Confirma la reconstrucción completa.")
                    await self._identity_call(self.ratings.repair_scope, guild.id, form.scope.data)
                    await self._identity_call(self.moderation.record_action, guild.id, actor, "rating_repair", form.scope.data)
                    await self._refresh_inhouse_boards(guild)
                return {"status": 0, "notifications": [{"message": "Operación competitiva completada.", "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error):
                return _error("No se pudo actualizar el MMR.")
        return {"status": 0, "web_content": {"source": '<div class="trini-tp-settings"><h3>Reglas competitivas</h3><p>Los cambios afectan a las nuevas reservas.</p><form method="get"><label>Ámbito <input type="number" min="0" name="scope" value="{{ form.scope.data|e }}"></label><label>Cola <input type="number" min="1" name="queue_id" value="{{ (form.queue_id.data or "")|e }}"></label><button type="submit">Cargar configuración</button></form>{{ form|safe }}</div>', "form": form}}

    @dashboard_page(name="matches", description="Partidas y resultados", methods=("GET", "POST"), context_ids=["guild_id", "user_id"])
    async def rpc_matches(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        import wtforms
        class ResultForm(kwargs["Form"]):
            game_id = wtforms.IntegerField("ID de partida", validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=1)])
            action = wtforms.SelectField("Acción", choices=[("a", "Gana A"), ("b", "Gana B"), ("void", "Anular")])
            reason = wtforms.StringField("Motivo", validators=[wtforms.validators.InputRequired(), wtforms.validators.Length(max=500)])
            submit = wtforms.SubmitField("Aplicar")
        form = ResultForm()
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                actor = kwargs["user"].id
                if form.action.data == "void":
                    await self._identity_call(self.matches.staff_void, guild.id, form.game_id.data, actor, form.reason.data)
                else:
                    await self._identity_call(self.matches.staff_result, guild.id, form.game_id.data, actor, form.action.data, form.reason.data)
                try:
                    failures = await self._inhouse_refresh_corrected_result(guild, form.game_id.data)
                    if failures:
                        return {"status": 0, "notifications": [{"message": "Resultado guardado; no se pudieron actualizar todos los mensajes de Discord.", "category": "warning"}], "redirect_url": kwargs["request_url"]}
                except Exception:
                    return {"status": 0, "notifications": [{"message": "Resultado guardado; no se pudieron actualizar todos los mensajes de Discord.", "category": "warning"}], "redirect_url": kwargs["request_url"]}
                return {"status": 0, "notifications": [{"message": "Resultado actualizado.", "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error):
                return _error("No se pudo actualizar el resultado.")
        rows = await self._identity_call(self.matches.recent_matches, guild.id, 30)
        source = '<div class="trini-tp-settings"><h3>Partidas recientes</h3><table class="table"><tr><th>ID</th><th>Modalidad</th><th>Estado</th><th>Resultado</th></tr>{% for r in rows %}<tr><td>{{ r.id|e }}</td><td>{{ r.mode|e }}</td><td>{{ r.result_state|e }}</td><td>{{ (r.winner or "—")|e }}</td></tr>{% endfor %}</table><h4>Resolver o anular</h4>{{ form|safe }}</div>'
        return {"status": 0, "web_content": {"source": source, "rows": rows, "form": form}}

    @dashboard_page(name="moderation", description="Suspensiones y registro", methods=("GET", "POST"), context_ids=["guild_id", "user_id"])
    async def rpc_moderation(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        import wtforms
        class ModerationForm(kwargs["Form"]):
            action = wtforms.SelectField("Acción", choices=[("suspend", "Suspender"), ("revoke", "Revocar")])
            target = wtforms.IntegerField("ID de usuario o de suspensión", validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=1)])
            minutes = wtforms.IntegerField("Minutos (para suspender)", default=60, validators=[wtforms.validators.NumberRange(min=1, max=525600)])
            reason = wtforms.StringField("Motivo", validators=[wtforms.validators.InputRequired(), wtforms.validators.Length(max=500)])
            submit = wtforms.SubmitField("Aplicar")
        form = ModerationForm()
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                actor = kwargs["user"]
                case = await self._identity_call(self.moderation.get_case, guild.id, form.target.data) if form.action.data == "revoke" else None
                target_id = case["user_id"] if case else form.target.data
                target = guild.get_member(target_id) if target_id else None
                if not target or not await self._can_moderate_target(guild, actor, target):
                    return _error("No puedes moderar a este miembro.")
                if form.action.data == "suspend":
                    await self._suspend_player(guild, target.id, actor.id, form.reason.data, form.minutes.data * 60)
                else:
                    await self._identity_call(self.moderation.revoke, guild.id, form.target.data, actor.id, form.reason.data)
                return {"status": 0, "notifications": [{"message": "Moderación actualizada.", "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error):
                return _error("No se pudo actualizar la moderación.")
        active = await self._identity_call(self.moderation.suspensions, guild.id)
        cases = await self._identity_call(self.moderation.cases, guild.id)
        actions = await self._identity_call(self.moderation.history, guild.id)
        source = '<div class="trini-tp-settings"><h3>Suspensiones activas</h3><table class="table"><tr><th>ID</th><th>Usuario</th><th>Hasta</th><th>Motivo</th></tr>{% for s in active %}<tr><td>{{ s.id|e }}</td><td>{{ s.user_id|e }}</td><td>{{ s.expires_at|e }}</td><td>{{ s.reason|e }}</td></tr>{% endfor %}</table>{{ form|safe }}<h4>Historial de suspensiones</h4><ul>{% for s in cases %}<li>#{{ s.id|e }} · {{ s.user_id|e }} · {{ s.created_at|e }} → {{ s.expires_at|e }} · {{ s.reason|e }}{% if s.revoked_at %} · revocada {{ s.revoked_at|e }}{% endif %}</li>{% endfor %}</ul><h4>Acciones recientes</h4><ul>{% for a in actions %}<li>{{ a.created_at|e }} · {{ a.action|e }} · actor {{ a.actor_id|e }} · usuario {{ a.subject_id|e }} · {{ a.reason|e }}</li>{% endfor %}</ul></div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "active": active, "cases": cases, "actions": actions}}

    @dashboard_page(name="identities", description="Identidades y conflictos", methods=("GET", "POST"), context_ids=["guild_id", "user_id"])
    async def rpc_identities(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        import wtforms
        class IdentityForm(kwargs["Form"]):
            user_id = wtforms.IntegerField("ID del jugador", validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=1)])
            action = wtforms.SelectField("Acción", choices=[("view", "Consultar"), ("add", "Añadir cuenta"), ("rename", "Cambiar Riot ID"), ("primary", "Cuenta principal"), ("retire", "Retirar cuenta"), ("alias", "Añadir alias"), ("remove_alias", "Retirar alias")])
            account_id = wtforms.IntegerField("ID de cuenta", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            name = wtforms.StringField("Riot ID o alias", validators=[wtforms.validators.Optional(), wtforms.validators.Length(max=100)])
            submit = wtforms.SubmitField("Aplicar")
        form = IdentityForm()
        profile = None
        events = []
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            target = guild.get_member(form.user_id.data)
            actor = kwargs["user"]
            if target is None:
                return _error("El jugador no pertenece al servidor.")
            if form.action.data != "view" and not await self._can_moderate_target(guild, actor, target):
                return _error("No puedes modificar la identidad de este miembro.")
            try:
                profile = await self._identity_staff_action(guild.id, target.id, actor.id, form.action.data, form.account_id.data, form.name.data)
                events = (await self._identity_call(self.identity.list_events, guild.id, target.id))[-50:]
            except (ValueError, sqlite3.Error):
                return _error("No se pudo actualizar la identidad; revisa el conflicto o los datos.")
        source = '<div class="trini-tp-settings"><h3>Identidades de jugadores</h3><p>Los Riot ID son declaraciones de la comunidad; no se verifica la titularidad.</p>{{ form|safe }}{% if profile %}<h4>Cuentas</h4><ul>{% for a in profile.accounts %}<li>{{ a[0]|e }} · {{ a[1]|e }}{% if a[2] %} · principal{% endif %}</li>{% endfor %}</ul><h4>Alias</h4><ul>{% for a in profile.aliases %}<li>{{ a|e }}</li>{% endfor %}</ul><h4>Historial de nombres</h4><ul>{% for a in profile.history %}<li>{{ a[0]|e }} · {{ a[1]|e }}</li>{% endfor %}</ul><h4>Cambios recientes</h4><ul>{% for e in events %}<li>{{ e[5]|e }} · actor {{ e[0]|e }} · {{ e[1]|e }} · {{ (e[3] or "—")|e }} → {{ (e[4] or "—")|e }}</li>{% endfor %}</ul>{% endif %}</div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "profile": profile, "events": events}}

    @dashboard_page(name="scrims", description="Publicaciones y encuentros de Scrims", methods=("GET", "POST"), context_ids=["guild_id", "user_id"], optional_kwargs=["page"])
    async def rpc_scrims(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        try:
            page = int(_query(kwargs, "page", 0))
            if page < 0 or page > 100000:
                raise ValueError("Invalid page")
        except (TypeError, ValueError):
            return _error("Página o ámbito inválido.")
        import wtforms
        class ScrimForm(kwargs["Form"]):
            encounter_id = wtforms.IntegerField("ID de encuentro de Scrim nueva", validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=1)])
            action = wtforms.SelectField("Acción", choices=[("history", "Consultar historial"), ("close", "Finalizar encuentro"), ("reopen", "Reabrir encuentro")])
            submit = wtforms.SubmitField("Aplicar")
        form = ScrimForm()
        history = None
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            try:
                if form.action.data == "close":
                    await self._identity_call(self.training.close_encounter, guild.id, form.encounter_id.data, kwargs["user"].id, True)
                elif form.action.data == "reopen":
                    await self._identity_call(self.training.reopen_encounter, guild.id, form.encounter_id.data, kwargs["user"].id, True)
                history = await self._identity_call(self.training.history, guild.id, form.encounter_id.data)
                history = [{key: item[key] for key in ("id", "status", "winner")} for item in history]
            except (ValueError, sqlite3.Error):
                return _error("No se pudo gestionar el encuentro.")
        posts = await self._identity_call(self.training.list_posts, guild.id)
        posts = [{key: item[key] for key in ("id", "status", "start_at")} for item in posts]
        legacy = await self.config.guild(guild).scrims()
        legacy_posts = [{"id": item.get("id"), "status": item.get("status"), "start": item.get("start"), "score": item.get("score")} for item in legacy.values()]
        legacy_posts.sort(key=lambda item: int(item.get("id") or 0), reverse=True)
        start = page * 20
        source = '<div class="trini-tp-settings"><h3>Scrims nuevas</h3><p>Las publicaciones S- y sus encuentros tienen identificadores distintos.</p><div class="table-responsive"><table class="table"><tr><th>Publicación</th><th>Estado</th><th>Inicio</th></tr>{% for p in posts %}<tr><td>S-{{ p.id|e }}</td><td>{{ p.status|e }}</td><td>{{ p.start_at|e }}</td></tr>{% endfor %}</table></div><h4>Gestionar encuentro de Scrim nueva</h4>{{ form|safe }}{% if history is not none %}<h4>Partidas del encuentro</h4><ul>{% for g in history %}<li>Partida {{ g.id|e }} · {{ g.status|e }} · {{ (g.winner or "—")|e }}</li>{% endfor %}</ul>{% endif %}<h3>Scrims heredadas</h3><p>Las publicaciones L- se gestionan con los comandos heredados de Discord.</p><div class="table-responsive"><table class="table"><tr><th>Publicación</th><th>Estado</th><th>Inicio</th><th>Resultado histórico</th></tr>{% for p in legacy %}<tr><td>L-{{ p.id|e }}</td><td>{{ p.status|e }}</td><td>{{ p.start|e }}</td><td>{{ (p.score or "—")|e }}</td></tr>{% endfor %}</table></div><p>{% if page > 0 %}<a href="?page={{ (page-1)|e }}">Anterior</a> · {% endif %}Página {{ (page+1)|e }}{% if has_next %} · <a href="?page={{ (page+1)|e }}">Siguiente</a>{% endif %}</p></div>'
        return {"status": 0, "web_content": {"source": source, "form": form, "posts": posts, "legacy": legacy_posts[start:start + 20], "history": history, "page": page, "has_next": start + 20 < len(legacy_posts)}}

    @dashboard_page(name="recovery", description="Recuperación de controles", methods=("GET", "POST"), context_ids=["guild_id", "user_id"])
    async def rpc_recovery(self, guild_id: int, **kwargs):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return _error("Servidor no encontrado.")
        denied = await self._dashboard_denied(guild, kwargs, mod=True)
        if denied:
            return denied
        import discord
        import wtforms
        class RecoveryForm(kwargs["Form"]):
            action = wtforms.SelectField("Acción", choices=[("queue", "Restaurar cola"), ("ready", "Restaurar confirmación"), ("lobby", "Restaurar lobby"), ("scrim_thread", "Recuperar hilo de Scrim"), ("scrim_panel", "Restaurar controles de Scrim"), ("rankings", "Actualizar clasificaciones"), ("post_ranking", "Publicar clasificación")])
            resource_id = wtforms.IntegerField("ID de cola, reserva, encuentro o canal", validators=[wtforms.validators.Optional(), wtforms.validators.NumberRange(min=1)])
            scope = wtforms.IntegerField("Ámbito de clasificación (0 = global)", default=0, validators=[wtforms.validators.InputRequired(), wtforms.validators.NumberRange(min=0)])
            submit = wtforms.SubmitField("Recuperar")
        form = RecoveryForm()
        if kwargs.get("method") == "POST" and form.validate_on_submit() and await form.validate_dpy_converters():
            action, resource = form.action.data, form.resource_id.data
            if action in ("queue", "rankings", "post_ranking"):
                admin_denied = await self._dashboard_denied(guild, kwargs)
                if admin_denied:
                    return admin_denied
            if action != "rankings" and not resource:
                return _error("Indica el ID del recurso.")
            try:
                if action == "queue":
                    await self._inhouse_restore_queue(guild, resource)
                elif action == "lobby":
                    await self._inhouse_open_lobby(guild, resource)
                elif action in ("scrim_thread", "scrim_panel"):
                    encounter = await self._identity_call(self.training.get_encounter, guild.id, resource)
                    if action == "scrim_thread":
                        post = await self._identity_call(self.training.get_post, guild.id, encounter["post_id"])
                        channel = guild.get_channel(post["channel_id"])
                        if not isinstance(channel, discord.TextChannel):
                            raise ValueError("Scrim publication channel is unavailable")
                        await self._training_open_thread(guild, resource, channel)
                    else:
                        from .training_ui import EncounterView
                        thread = guild.get_thread(encounter["thread_id"]) if encounter["thread_id"] else None
                        games = await self._identity_call(self.training.history, guild.id, resource)
                        if thread is None or thread.type != discord.ChannelType.private_thread or not games:
                            raise ValueError("Scrim thread or game is unavailable")
                        proposal = await self._identity_call(self.training.pending_proposal, guild.id, resource)
                        message = await thread.send("Controles de Scrim restaurados.", view=EncounterView(self))
                        try:
                            await self._identity_call(self.training.bind_control, guild.id, resource, message.id, games[-1]["id"], proposal["id"] if proposal else None)
                        except Exception:
                            try:
                                await message.edit(view=None)
                            except discord.HTTPException:
                                log.warning("Could not disable unbound Scrim controls")
                            raise
                elif action == "rankings":
                    if await self._refresh_inhouse_boards(guild):
                        raise ValueError("Some leaderboard messages could not be refreshed")
                elif action == "post_ranking":
                    from .inhouse_ui import RankingView
                    channel = guild.get_channel(resource)
                    if not isinstance(channel, discord.TextChannel):
                        raise ValueError("Invalid channel")
                    message = await channel.send(embed=await self._inhouse_ranking_embed(guild.id, form.scope.data, 0), view=RankingView(self))
                    try:
                        await self._identity_call(self.ratings.set_board, guild.id, channel.id, message.id, form.scope.data)
                    except (ValueError, sqlite3.Error):
                        try:
                            await message.edit(view=None)
                        except discord.HTTPException:
                            pass
                        raise
                elif action == "ready":
                    reservation = await self._identity_call(self.queues.get_reservation, guild.id, resource)
                    if reservation["status"] != "ready":
                        raise ValueError("Ready check is no longer active")
                    channel = guild.get_channel(reservation["notice_channel_id"]) if reservation["notice_channel_id"] else None
                    if reservation["notice_message_id"] and channel is None:
                        raise ValueError("Ready check channel is unavailable")
                    if channel and reservation["notice_message_id"]:
                        try:
                            await channel.fetch_message(reservation["notice_message_id"])
                        except discord.NotFound:
                            await self._identity_call(self.queues.clear_missing_notice, guild.id, resource, reservation["notice_message_id"])
                            reservation["notice_message_id"] = None
                    if not reservation["notice_message_id"]:
                        await self._inhouse_publish_ready(guild, resource)
                else:
                    raise ValueError("Invalid recovery action")
                await self._identity_call(self.moderation.record_action, guild.id, kwargs["user"].id, {"queue": "recover_queue", "ready": "recover_ready", "lobby": "recover_lobby", "scrim_thread": "recover_scrim_thread", "scrim_panel": "recover_scrim_panel", "rankings": "refresh_rankings", "post_ranking": "post_ranking"}[action], resource or "")
                return {"status": 0, "notifications": [{"message": "Recuperación solicitada.", "category": "success"}], "redirect_url": kwargs["request_url"]}
            except (ValueError, sqlite3.Error, discord.HTTPException):
                return _error("No se pudo recuperar el recurso; comprueba el estado y los permisos.")
        return {"status": 0, "web_content": {"source": '<div class="trini-tp-settings"><h3>Recuperación</h3><p>Usa el ID de encuentro para recuperar su hilo privado o sus controles; el ID de reserva aparece en la confirmación. Restaurar controles publica un mensaje nuevo; recuperar un hilo puede crear otro si falta. Actualizar clasificaciones modifica los mensajes existentes.</p>{{ form|safe }}</div>', "form": form}}
