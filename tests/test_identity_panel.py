import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class FakeItem:
    def __init__(self, *args, **kwargs):
        self.__dict__.update(kwargs)


class FakeView:
    def __init__(self, **kwargs):
        self.children = []
        for name in ("previous", "next", "accounts", "add", "rename", "primary", "retire", "add_alias", "remove_alias", "show_history", "accept", "start", "result", "again", "decline", "lineup", "save", "join", "leave", "side_a", "side_b", "finish", "confirm", "dispute", "configure", "fill", "submit", "duo", "disband", "ready", "winner_a", "winner_b", "top", "jungle", "mid", "adc", "support", "manage", "toggle_queue", "toggle_suspend", "toggle_scope", "toggle_test", "ready_timeout", "toggle_duo", "toggle_fill", "toggle_secondary", "role_previous", "role_next", "role_clear"):
            if hasattr(type(self), name):
                setattr(self, name, FakeItem(disabled=False))

    def add_item(self, item):
        self.children.append(item)

    def stop(self):
        self.stopped = True


class FakeModal(FakeView):
    pass


class FakeEmbed:
    def __init__(self, **kwargs):
        self.fields = []

    def add_field(self, **kwargs):
        self.fields.append(kwargs)

    def set_footer(self, **kwargs):
        pass


def button(**kwargs):
    return lambda fn: fn


fake_discord = SimpleNamespace(
    ui=SimpleNamespace(View=FakeView, Select=FakeItem, UserSelect=FakeItem, Modal=FakeModal,
                       TextInput=FakeItem, button=button),
    ButtonStyle=SimpleNamespace(success=1, secondary=2, primary=3, danger=4),
    SelectOption=FakeItem, Embed=FakeEmbed,
    Colour=SimpleNamespace(blurple=lambda: 1),
    utils=SimpleNamespace(escape_markdown=lambda text: text),
)
spec = importlib.util.spec_from_file_location("identity_panel_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "identity_panel.py")
panel = importlib.util.module_from_spec(spec)
fake_i18n = types.ModuleType("redbot.core.i18n")
fake_i18n.Translator = lambda *args: lambda text: text
with patch.dict(sys.modules, {"discord": fake_discord, "redbot": types.ModuleType("redbot"), "redbot.core": types.ModuleType("redbot.core"), "redbot.core.i18n": fake_i18n}):
    spec.loader.exec_module(panel)


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = {"accounts": [(1, "A#EUW", 1)], "aliases": [], "history": [(1, "A#EUW")]}
        self.store = SimpleNamespace(list_profile=lambda guild_id, user_id: self.profile)
        self.view = panel.IdentityPanel(self.store, 7, 42, self.profile)

    def interaction(self, guild_id=7, user_id=42):
        return SimpleNamespace(guild_id=guild_id, user=SimpleNamespace(id=user_id),
                               response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock()),
                               followup=SimpleNamespace(send=AsyncMock()))

    async def test_only_owner_in_correct_guild_can_use_view(self):
        self.assertTrue(await self.view.interaction_check(self.interaction()))
        for interaction in (self.interaction(user_id=99), self.interaction(guild_id=8)):
            self.assertFalse(await self.view.interaction_check(interaction))
            interaction.response.send_message.assert_awaited_once()

    async def test_selection_required_for_mutation(self):
        interaction = self.interaction()
        self.assertFalse(await self.view.require_selection(interaction))
        interaction.response.send_message.assert_awaited_once()

    async def test_expired_selection_and_database_errors_are_reported(self):
        interaction = self.interaction()
        def stale(*args):
            raise ValueError("Account not found")
        await self.view.perform(interaction, stale, ())
        self.assertIn("Account not found", interaction.followup.send.await_args.args[0])

    async def test_pagination_never_exceeds_discord_select_limit(self):
        profile = {"accounts": [(i, f"name{i}#EUW", 0) for i in range(60)], "aliases": [], "history": []}
        view = panel.IdentityPanel(self.store, 7, 42, profile, page=1)
        self.assertEqual(len(view.children[0].options), 4)
        last = panel.IdentityPanel(self.store, 7, 42, profile, page=14)
        self.assertEqual(len(last.children[0].options), 4)
        self.assertTrue(last.next.disabled)

    async def test_panel_stops_accepting_interactions_after_unload(self):
        self.view.is_active = lambda: False
        interaction = self.interaction()
        self.assertFalse(await self.view.interaction_check(interaction))
        interaction.response.send_message.assert_awaited_once()

    async def test_store_failure_is_reported_without_exposing_database_details(self):
        interaction = self.interaction()
        def fail():
            raise sqlite3.OperationalError("sensitive database path")
        with self.assertLogs(panel.log, level="ERROR"):
            await self.view.perform(interaction, fail, ())
        self.assertNotIn("sensitive database path", interaction.followup.send.await_args.args[0])

    async def test_success_invalidates_old_panel_and_edits_message(self):
        interaction = self.interaction()
        interaction.message = SimpleNamespace(edit=AsyncMock())
        await self.view.perform(interaction, lambda: None, ())
        self.assertTrue(self.view.invalidated)
        self.assertTrue(self.view.stopped)
        interaction.message.edit.assert_awaited_once()
        self.assertFalse(await self.view.interaction_check(self.interaction()))

    async def test_invalidated_panel_cannot_submit_stale_action(self):
        interaction = self.interaction()
        self.view.invalidated = True
        called = []
        await self.view.perform(interaction, lambda: called.append(True), ())
        self.assertEqual(called, [])
