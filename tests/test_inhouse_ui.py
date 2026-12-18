import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_identity_panel import fake_discord, fake_i18n

spec = importlib.util.spec_from_file_location("inhouse_ui_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "inhouse_ui.py")
ui = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"discord": fake_discord, "redbot.core.i18n": fake_i18n}):
    spec.loader.exec_module(ui)


class InhouseUITests(unittest.IsolatedAsyncioTestCase):
    def interaction(self, user_id):
        return SimpleNamespace(user=SimpleNamespace(id=user_id),
                               response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                               followup=SimpleNamespace(send=AsyncMock()))

    async def test_preference_panel_rejects_another_user(self):
        view = ui.PreferenceView(SimpleNamespace(position_icon=lambda lane: "🔄"), 1, 42)
        intruder = self.interaction(43)
        self.assertFalse(await view.interaction_check(intruder))
        intruder.response.send_message.assert_awaited_once()
        self.assertTrue(await view.interaction_check(self.interaction(42)))

    async def test_persistent_views_can_be_constructed(self):
        for cls in (ui.QueueView, ui.DuoInviteView, ui.ReadyView, ui.InhouseLobbyView, ui.RankingView):
            self.assertIsNotNone(cls(SimpleNamespace()))

    async def test_position_options_keep_text_and_use_configured_icons(self):
        cog = SimpleNamespace(position_icon=lambda lane: f"icon-{lane}")
        select = ui.PositionSelect(cog)
        self.assertEqual([(option.label, option.emoji) for option in select.options[:2]], [("TOP", "icon-top"), ("JUNGLE", "icon-jungle")])
        self.assertEqual((select.options[-1].label, select.options[-1].emoji), ("Fill", "icon-fill"))
