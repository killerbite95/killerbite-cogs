import importlib.util
import ast
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class Cog:
    @staticmethod
    def listener():
        return lambda function: function


red = types.ModuleType("redbot")
core = types.ModuleType("redbot.core")
core.commands = SimpleNamespace(Cog=Cog)
bot_module = types.ModuleType("redbot.core.bot")
bot_module.Red = object
spec = importlib.util.spec_from_file_location("dashboard_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "dashboard_integration.py")
dashboard = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"redbot": red, "redbot.core": core, "redbot.core.bot": bot_module}):
    spec.loader.exec_module(dashboard)


class DashboardSecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.member = SimpleNamespace(id=10, guild_permissions=SimpleNamespace(administrator=False, manage_guild=False))
        self.guild = SimpleNamespace(id=1, get_member=lambda uid: self.member if uid == 10 else None)
        self.page = dashboard.DashboardIntegration()
        self.page.bot = SimpleNamespace(owner_ids={99}, get_guild=lambda gid: self.guild if gid == 1 else None,
                                        is_admin=AsyncMock(return_value=False), is_mod=AsyncMock(return_value=True))

    async def test_untrusted_user_id_cannot_impersonate_owner_or_member(self):
        self.assertEqual((await self.page._dashboard_denied(self.guild, {"user_id": 99}))["error_code"], 403)
        self.assertEqual((await self.page._dashboard_denied(self.guild, {"user_id": 10}, mod=True))["error_code"], 403)
        with patch.object(dashboard, "_draft_text", side_effect=lambda text: text):
            denied = await self.page.rpc_nan_policy(1, user_id=99, user=SimpleNamespace(id=10), method="POST")
        self.assertEqual(denied["error_code"], 403)

    async def test_registration_supports_both_loading_orders_and_default_page(self):
        calls, pages = [], {}
        def add_third_party(cog):
            calls.append(cog)
            for name in dir(cog):
                method = getattr(cog, name)
                parameters = getattr(method, "__dashboard_decorator_params__", None)
                if parameters:
                    args, options = parameters
                    self.assertFalse(args)
                    pages[options.get("name")] = options
        handler = SimpleNamespace(add_third_party=add_third_party)
        dashboard_cog = SimpleNamespace(rpc=SimpleNamespace(third_parties_handler=handler))
        self.page.bot.get_cog = lambda name: dashboard_cog if name == "Dashboard" else None
        self.assertTrue(self.page._dashboard_register())
        await self.page.on_dashboard_cog_add(dashboard_cog)
        self.assertTrue(self.page._dashboard_register())
        self.assertEqual(calls, [self.page])
        args, options = self.page.rpc_home.__dashboard_decorator_params__
        self.assertIsNone(options["name"])
        self.assertEqual(options["context_ids"], ["guild_id", "user_id"])
        self.assertIn("GET", options["methods"])
        self.assertTrue({None, "overview", "scrims", "queues", "matches", "leaderboard", "profile", "identities", "moderation", "recovery", "arencup", "nan"}.issubset(pages))
        self.assertTrue(all("guild_id" in page["context_ids"] and "user_id" in page["context_ids"] for page in pages.values()))

    async def test_dashboard_loaded_after_cog_registers_once(self):
        self.page.bot.get_cog = lambda name: None
        self.assertFalse(self.page._dashboard_register())
        handler = SimpleNamespace(add_third_party=unittest.mock.Mock())
        dashboard_cog = SimpleNamespace(rpc=SimpleNamespace(third_parties_handler=handler))
        await self.page.on_dashboard_cog_add(dashboard_cog)
        await self.page.on_dashboard_cog_add(dashboard_cog)
        handler.add_third_party.assert_called_once_with(self.page)

    async def test_cog_and_dashboard_reload_each_register_new_instance_once(self):
        first_handler = SimpleNamespace(add_third_party=unittest.mock.Mock())
        first = SimpleNamespace(rpc=SimpleNamespace(third_parties_handler=first_handler))
        self.page.bot.get_cog = lambda name: first
        self.page._dashboard_register()
        reloaded = dashboard.DashboardIntegration()
        reloaded.bot = self.page.bot
        reloaded._dashboard_register()
        await reloaded.on_dashboard_cog_add(first)
        self.assertEqual(first_handler.add_third_party.call_args_list, [unittest.mock.call(self.page), unittest.mock.call(reloaded)])
        second_handler = SimpleNamespace(add_third_party=unittest.mock.Mock())
        second = SimpleNamespace(rpc=SimpleNamespace(third_parties_handler=second_handler))
        await reloaded.on_dashboard_cog_add(second)
        await reloaded.on_dashboard_cog_add(second)
        await reloaded.on_dashboard_cog_add(first)
        second_handler.add_third_party.assert_called_once_with(reloaded)
        self.assertEqual(first_handler.add_third_party.call_count, 2)

    async def test_failed_registration_logs_safe_cause_and_allows_retry(self):
        secret = "secret-in-handler-error"
        handler = SimpleNamespace(add_third_party=unittest.mock.Mock(side_effect=[RuntimeError(secret), None]))
        instance = SimpleNamespace(rpc=SimpleNamespace(third_parties_handler=handler))
        self.page.bot.get_cog = lambda name: instance
        with self.assertLogs(dashboard.log, level="ERROR") as captured:
            self.assertFalse(self.page._dashboard_register())
        record = captured.records[0]
        self.assertIn("RuntimeError", record.getMessage())
        self.assertIn("stage=add_third_party", record.getMessage())
        self.assertNotIn(secret, record.getMessage())
        self.assertIsNone(record.exc_info)
        self.assertTrue(self.page._dashboard_register())
        await self.page.on_dashboard_cog_add(instance)
        self.assertEqual(handler.add_third_party.call_count, 2)

    async def test_setup_registers_after_cog_is_added(self):
        path = Path(__file__).resolve().parents[1] / "scrims_lol" / "__init__.py"
        node = next(n for n in ast.parse(path.read_text(encoding="utf-8")).body if isinstance(n, ast.AsyncFunctionDef) and n.name == "setup")
        node.args.args[0].annotation = None
        node.returns = None
        fake_cog = SimpleNamespace(_dashboard_register=lambda: events.append("register"))
        events = []
        async def add_cog(cog):
            self.assertIs(cog, fake_cog)
            events.append("add")
        scope = {"ScrimsLoL": lambda bot: fake_cog}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), "exec"), scope)
        await scope["setup"](SimpleNamespace(add_cog=add_cog))
        self.assertEqual(events, ["add", "register"])

    async def test_default_page_rejects_non_moderator_and_unknown_guild(self):
        self.page.bot.is_mod.return_value = False
        denied = await self.page.rpc_home(1, user=SimpleNamespace(id=10))
        self.assertEqual(denied["error_code"], 403)
        missing = await self.page.rpc_home(2, user=SimpleNamespace(id=10))
        self.assertIn("Servidor no encontrado", missing["web_content"]["message"])

    async def test_scrims_dashboard_separates_colliding_publications(self):
        class FakeForm:
            pass
        def field(*args, **kwargs):
            return object()
        forms = SimpleNamespace(IntegerField=field, SelectField=field, SubmitField=field,
                                validators=SimpleNamespace(InputRequired=field, NumberRange=field))
        self.page.training = SimpleNamespace(list_posts=object())
        self.page._identity_call = AsyncMock(return_value=[{"id": 1, "status": "open", "start_at": 10}])
        legacy = AsyncMock(return_value={"1": {"id": 1, "status": "closed", "start": 10, "score": "1-0"}})
        self.page.config = SimpleNamespace(guild=lambda guild: SimpleNamespace(scrims=legacy))
        with patch.dict(sys.modules, {"wtforms": forms}):
            result = await self.page.rpc_scrims(1, user=SimpleNamespace(id=10), method="GET", Form=FakeForm)
        content = result["web_content"]
        self.assertIn("S-{{ p.id|e }}", content["source"])
        self.assertIn("L-{{ p.id|e }}", content["source"])
        self.assertEqual(content["posts"][0]["id"], content["legacy"][0]["id"])
        self.page._identity_call.assert_awaited_once_with(self.page.training.list_posts, 1)

    async def test_scrims_invalid_page_is_rejected_before_any_mutation(self):
        self.page.training = SimpleNamespace(close_encounter=object())
        self.page._identity_call = AsyncMock()
        result = await self.page.rpc_scrims(1, user=SimpleNamespace(id=10), method="POST", page="-1")
        self.assertIn("inválido", result["web_content"]["message"])
        self.page._identity_call.assert_not_awaited()

    async def test_home_uses_guild_scoped_counts_and_does_not_read_credentials(self):
        self.page.queues = SimpleNamespace(list_queues=object())
        self.page.matches = SimpleNamespace(recent_matches=object(), active_count=object())
        self.page.training = SimpleNamespace(list_posts=object())
        answers = {self.page.queues.list_queues: [{"enabled": 1}, {"enabled": 0}],
                   self.page.matches.recent_matches: [{"status": "finished"}],
                   self.page.matches.active_count: 7, self.page.training.list_posts: []}
        async def call(function, guild_id, *args):
            self.assertEqual(guild_id, 1)
            return answers[function]
        self.page._identity_call = call
        self.page.bot.get_shared_api_tokens = AsyncMock(side_effect=AssertionError("credentials requested"))
        result = await self.page.rpc_home(1, user=SimpleNamespace(id=10), request_url="/dashboard/1/third-party/ScrimsLoL")
        content = result["web_content"]
        self.assertEqual((content["open_queues"], content["active_matches"]), (1, 7))
        self.assertNotIn("api_key", repr(result))
        self.page.bot.get_shared_api_tokens.assert_not_awaited()

    async def test_integration_pages_do_not_return_credentials_or_responses(self):
        class Field:
            def __init__(self, *args, **kwargs):
                self.data = None
        def validator(*args, **kwargs):
            return object()
        forms = SimpleNamespace(SelectField=Field, BooleanField=Field, IntegerField=Field,
                                StringField=Field, SubmitField=Field,
                                validators=SimpleNamespace(Optional=validator, NumberRange=validator, Length=validator))
        i18n = types.ModuleType("redbot.core.i18n")
        i18n.set_contextual_locales_from_guild = AsyncMock()
        self.page.bot.is_admin.return_value = True
        self.page.bot.get_shared_api_tokens = AsyncMock(side_effect=AssertionError("credentials requested"))
        self.page.nan_store = SimpleNamespace(guild_settings=object(), recent_jobs=object())
        self.page.arencup_store = SimpleNamespace(authorization=object(), settings=object())
        answers = {self.page.nan_store.guild_settings: None, self.page.nan_store.recent_jobs: [],
                   self.page.arencup_store.authorization: None, self.page.arencup_store.settings: None}
        async def call(function, guild_id, *args):
            self.assertEqual(guild_id, 1)
            return answers[function]
        self.page._identity_call = call
        with patch.dict(sys.modules, {"wtforms": forms, "redbot.core.i18n": i18n}), patch.object(dashboard, "_draft_text", side_effect=lambda text: text):
            recognition = await self.page.rpc_nan(1, user=SimpleNamespace(id=10), method="GET", Form=object)
            draft = await self.page.rpc_arencup(1, user=SimpleNamespace(id=10), method="GET", Form=object)
        for result in (recognition, draft):
            self.assertNotIn("api_key", repr(result))
            self.assertNotIn("Bearer", repr(result))
            self.assertNotIn("fallback_suggestion", repr(result))
        self.page.bot.get_shared_api_tokens.assert_not_awaited()

    def test_owner_policy_is_hidden_from_nonowners_by_dashboard_metadata(self):
        self.assertTrue(self.page.rpc_nan_policy.__dashboard_decorator_params__[1]["is_owner"])

    async def test_scrim_thread_recovery_uses_encounter_and_publication_from_same_guild(self):
        values = {"action": "scrim_thread", "resource_id": 9, "scope": 0}
        class Field:
            def __init__(self, *args, **kwargs):
                pass
            def __set_name__(self, owner, name):
                self.name = name
            def __get__(self, instance, owner):
                return SimpleNamespace(data=values.get(self.name))
        class Form:
            def validate_on_submit(self):
                return True
            async def validate_dpy_converters(self):
                return True
        def validator(*args, **kwargs):
            return object()
        forms = SimpleNamespace(SelectField=Field, IntegerField=Field, SubmitField=Field,
                                validators=SimpleNamespace(Optional=validator, InputRequired=validator, NumberRange=validator))
        class TextChannel:
            pass
        discord = SimpleNamespace(TextChannel=TextChannel, HTTPException=type("HTTPException", (Exception,), {}))
        channel = TextChannel()
        self.guild.get_channel = lambda channel_id: channel if channel_id == 17 else None
        self.page.training = SimpleNamespace(get_encounter=object(), get_post=object())
        self.page.moderation = SimpleNamespace(record_action=object())
        calls = []
        async def call(function, guild_id, *args):
            calls.append((function, guild_id, args))
            self.assertEqual(guild_id, 1)
            if function is self.page.training.get_encounter:
                return {"post_id": 4}
            if function is self.page.training.get_post:
                return {"channel_id": 17}
        self.page._identity_call = call
        self.page._training_open_thread = AsyncMock()
        with patch.dict(sys.modules, {"wtforms": forms, "discord": discord}):
            result = await self.page.rpc_recovery(1, user=SimpleNamespace(id=10), method="POST", Form=Form, request_url="/return")
        self.assertEqual(result["redirect_url"], "/return")
        self.page._training_open_thread.assert_awaited_once_with(self.guild, 9, channel)
        self.assertIs(calls[-1][0], self.page.moderation.record_action)

    def test_dashboard_translation_escapes_text_and_preserves_template_controls(self):
        field = SimpleNamespace(label=SimpleNamespace(text="Nombre"), choices=[("create", "Crear")])
        response = {"web_content": {"source": "<h3>Equipo</h3><span>{{ user|e }}</span>", "form": [field]}, "notifications": [{"message": "Equipo actualizado."}]}
        with patch.object(dashboard, "_draft_text", side_effect=lambda text: "<" + text + ">"):
            localized = dashboard._localize_dashboard_response(response)
        self.assertIn("&lt;Team&gt;", localized["web_content"]["source"])
        self.assertIn("{{ user|e }}", localized["web_content"]["source"])
        self.assertEqual(field.label.text, "<Name>")
        self.assertEqual(field.choices[0][0], "create")
        self.assertEqual(localized["notifications"][0]["message"], "<Team updated.>")

    async def test_mod_has_moderation_access_but_not_queue_configuration(self):
        user = SimpleNamespace(id=10)
        self.assertIsNone(await self.page._dashboard_denied(self.guild, {"user": user}, mod=True))
        self.assertEqual((await self.page._dashboard_denied(self.guild, {"user": user}))["error_code"], 403)
        denied = await self.page.rpc_queues(1, user=user, method="POST")
        self.assertEqual(denied["error_code"], 403)
        denied_team = await self.page.rpc_teams_page(1, user=user, method="POST")
        self.assertEqual(denied_team["error_code"], 403)
        denied_draft = await self.page.rpc_arencup(1, user=user, method="POST")
        self.assertEqual(denied_draft["error_code"], 403)
        denied_recognition = await self.page.rpc_nan(1, user=user, method="POST")
        self.assertEqual(denied_recognition["error_code"], 403)

    async def test_cross_guild_user_has_no_permissions(self):
        user = SimpleNamespace(id=11)
        self.assertEqual((await self.page._dashboard_denied(self.guild, {"user": user}, mod=True))["error_code"], 403)

    async def test_invalid_form_never_calls_result_mutations(self):
        class InvalidForm:
            def validate_on_submit(self):
                return False
        def field(*args, **kwargs):
            return object()
        fake_forms = SimpleNamespace(IntegerField=field, SelectField=field, StringField=field, SubmitField=field,
                                     validators=SimpleNamespace(InputRequired=field, NumberRange=field, Length=field))
        self.page.matches = SimpleNamespace(staff_void=object(), staff_result=object(), recent_matches=object())
        self.page._identity_call = AsyncMock(return_value=[])
        with patch.dict(sys.modules, {"wtforms": fake_forms}):
            result = await self.page.rpc_matches(1, user=SimpleNamespace(id=10), method="POST", Form=InvalidForm)
        self.assertEqual(result["status"], 0)
        self.assertEqual(self.page._identity_call.await_count, 1)
        self.assertIs(self.page._identity_call.await_args.args[0], self.page.matches.recent_matches)

    async def test_valid_moderator_result_uses_authenticated_guild_and_actor(self):
        values = {"game_id": 42, "action": "b", "reason": "reviewed"}
        class Field:
            def __init__(self, *args, **kwargs):
                pass
            def __set_name__(self, owner, name):
                self.name = name
            def __get__(self, instance, owner):
                return SimpleNamespace(data=values.get(self.name))
        def validator(*args, **kwargs):
            return object()
        class ValidForm:
            def validate_on_submit(self):
                return True
            async def validate_dpy_converters(self):
                return True
        fake_forms = SimpleNamespace(IntegerField=Field, SelectField=Field, StringField=Field, SubmitField=Field,
                                     validators=SimpleNamespace(InputRequired=validator, NumberRange=validator, Length=validator))
        self.page.matches = SimpleNamespace(staff_void=object(), staff_result=object())
        self.page._identity_call = AsyncMock()
        self.page._inhouse_refresh_corrected_result = AsyncMock()
        with patch.dict(sys.modules, {"wtforms": fake_forms}):
            result = await self.page.rpc_matches(1, user=SimpleNamespace(id=10), method="POST", Form=ValidForm, request_url="/return")
        self.assertEqual(result["redirect_url"], "/return")
        self.page._identity_call.assert_awaited_once_with(self.page.matches.staff_result, 1, 42, 10, "b", "reviewed")

    async def test_manage_guild_alone_does_not_grant_moderation(self):
        self.member.guild_permissions.manage_guild = True
        self.page.bot.is_mod.return_value = False
        self.assertIsNone(await self.page._dashboard_denied(self.guild, {"user": SimpleNamespace(id=10)}))
        self.assertEqual((await self.page._dashboard_denied(self.guild, {"user": SimpleNamespace(id=10)}, mod=True))["error_code"], 403)

    async def test_leaderboard_provides_next_and_previous_links(self):
        self.page.ratings = SimpleNamespace(leaderboard=object())
        self.page._identity_call = AsyncMock(return_value=[{} for _ in range(21)])
        result = await self.page.rpc_leaderboard(1, user=SimpleNamespace(id=10), scope="3", page="1")
        content = result["web_content"]
        self.assertTrue(content["has_next"])
        self.assertEqual(len(content["rows"]), 20)
        self.assertIn("page-1", content["source"])
        self.assertIn("page+1", content["source"])

    async def test_rating_form_loads_saved_settings_on_get(self):
        self.page.bot.is_admin.return_value = True
        values = {"scope": 3, "queue_id": 4, "independent": True, "initial": 1200, "k": 17,
                  "placement_k": 55, "placement_games": 7, "scale": 400, "version": 2}
        class Field:
            def __init__(self, *args, **kwargs):
                self.data = None
        def validator(*args, **kwargs):
            return object()
        fake_forms = SimpleNamespace(IntegerField=Field, SelectField=Field, StringField=Field, SubmitField=Field,
                                     FloatField=Field, BooleanField=Field,
                                     validators=SimpleNamespace(InputRequired=validator, NumberRange=validator, Optional=validator))
        self.page.ratings = SimpleNamespace(current_settings=object())
        self.page._identity_call = AsyncMock(return_value=values)
        with patch.dict(sys.modules, {"wtforms": fake_forms}):
            result = await self.page.rpc_rating(1, user=SimpleNamespace(id=10), method="GET", Form=object, scope="3", queue_id="4")
        form = result["web_content"]["form"]
        self.assertEqual((form.k.data, form.initial.data, form.queue_id.data), (17, 1200, 4))
        self.page._identity_call.assert_awaited_once_with(self.page.ratings.current_settings, 1, 3, 4)
