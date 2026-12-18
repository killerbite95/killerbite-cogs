import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_identity_panel import FakeItem, fake_discord

fake_discord.ui.UserSelect = FakeItem
fake_i18n = types.ModuleType("redbot.core.i18n")
fake_i18n.Translator = lambda *args: lambda text: text
spec = importlib.util.spec_from_file_location("training_ui_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "training_ui.py")
module = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"discord": fake_discord, "redbot": types.ModuleType("redbot"), "redbot.core": types.ModuleType("redbot.core"), "redbot.core.i18n": fake_i18n}):
    spec.loader.exec_module(module)


class TrainingUITests(unittest.IsolatedAsyncioTestCase):
    async def test_lineup_view_restricts_user(self):
        view = module.LineupView(SimpleNamespace(position_icon=lambda lane: "🔄"), 123)
        response = SimpleNamespace(send_message=AsyncMock())
        self.assertFalse(await view.interaction_check(SimpleNamespace(user=SimpleNamespace(id=456), response=response)))
        response.send_message.assert_awaited_once()
        self.assertTrue(await view.interaction_check(SimpleNamespace(user=SimpleNamespace(id=123), response=response)))

    def test_persistent_views_can_be_constructed(self):
        module.TrainingPostView(SimpleNamespace())
        module.EncounterView(SimpleNamespace())
        module.ResultDecisionView(SimpleNamespace())

    async def test_result_buttons_restrict_user(self):
        view = module.ResultChoice(SimpleNamespace(), 88, 123)
        response = SimpleNamespace(send_message=AsyncMock())
        self.assertFalse(await view.interaction_check(SimpleNamespace(user=SimpleNamespace(id=456), response=response)))
        self.assertTrue(await view.interaction_check(SimpleNamespace(user=SimpleNamespace(id=123), response=response)))
