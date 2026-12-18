import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from test_identity_panel import fake_discord

fake_i18n = types.ModuleType("redbot.core.i18n")
fake_i18n.Translator = lambda *args: lambda text: text
spec = importlib.util.spec_from_file_location("credential_modal_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "credential_modal.py")
module = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"discord": fake_discord, "redbot": types.ModuleType("redbot"), "redbot.core": types.ModuleType("redbot.core"), "redbot.core.i18n": fake_i18n}):
    spec.loader.exec_module(module)


class CredentialModalTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_owner_can_write_and_response_does_not_expose_token(self):
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), set_shared_api_tokens=AsyncMock())
        modal = module.CredentialModal(bot, 1, "nan")
        modal.token_input.value = "synthetic-secret"
        response = SimpleNamespace(send_message=AsyncMock())
        await modal.on_submit(SimpleNamespace(user=SimpleNamespace(id=2), response=response))
        bot.set_shared_api_tokens.assert_not_awaited()
        await modal.on_submit(SimpleNamespace(user=SimpleNamespace(id=1), response=response))
        bot.set_shared_api_tokens.assert_awaited_once_with("nan", api_key="synthetic-secret")
        self.assertNotIn("synthetic-secret", str(response.send_message.await_args))
        self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])

    async def test_errors_do_not_expose_token(self):
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), set_shared_api_tokens=AsyncMock(side_effect=RuntimeError("synthetic-secret")))
        modal = module.CredentialModal(bot, 1, "arencup")
        modal.token_input.value = "synthetic-secret"
        response = SimpleNamespace(send_message=AsyncMock())
        await modal.on_submit(SimpleNamespace(user=SimpleNamespace(id=1), response=response))
        self.assertNotIn("synthetic-secret", str(response.send_message.await_args))
