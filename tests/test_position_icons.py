import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

spec = importlib.util.spec_from_file_location("position_icons_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "position_icons.py")
icons = importlib.util.module_from_spec(spec)
spec.loader.exec_module(icons)


class PositionIconTests(unittest.IsolatedAsyncioTestCase):
    async def test_names_resolve_only_application_emojis_and_missing_use_unicode(self):
        mapping = icons.PositionIcons()
        top = SimpleNamespace(name="Top_icon", available=True)
        missing = SimpleNamespace(name="Jungle_icon", available=False)
        bot = SimpleNamespace(fetch_application_emojis=AsyncMock(return_value=[top, missing, SimpleNamespace(name="Other", available=True)]))
        self.assertTrue(await mapping.refresh(bot))
        self.assertIs(mapping.get("top"), top)
        self.assertEqual(mapping.get("jungle"), icons.FALLBACKS["jungle"])
        self.assertEqual(mapping.get("fill"), icons.FALLBACKS["fill"])

    async def test_older_discord_and_failed_fetch_clear_stale_icons(self):
        mapping = icons.PositionIcons()
        bot = SimpleNamespace(fetch_application_emojis=AsyncMock(return_value=[SimpleNamespace(name="Top_icon", available=True)]))
        await mapping.refresh(bot)
        bot.fetch_application_emojis.side_effect = RuntimeError("network")
        self.assertFalse(await mapping.refresh(bot))
        self.assertEqual(mapping.get("top"), icons.FALLBACKS["top"])
        self.assertFalse(await mapping.refresh(SimpleNamespace()))
