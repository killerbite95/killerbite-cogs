import importlib.util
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
