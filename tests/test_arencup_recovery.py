"""Exercise the background recovery without a Red or Discord installation."""
import asyncio
import logging
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_scrims_legacy import load_method


class HTTPException(Exception):
    pass


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = load_method("_arencup_recover", {
            "asyncio": asyncio, "sqlite3": sqlite3, "log": logging.getLogger(__name__),
            "discord": SimpleNamespace(HTTPException=HTTPException),
            "build_bo1_payload": object(), "_": lambda value: value,
        })

    async def test_external_failure_only_schedules_a_retry(self):
        store = SimpleNamespace(uncaptured_games=Mock(return_value=[]),
            work_items=Mock(return_value=[{"guild_id": 1, "game_id": 2, "state": "created"}]),
            get=Mock(return_value={"state": "created"}),
            local_result=Mock(return_value={"status": "finished"}), schedule=Mock())
        async def call(function, *args):
            return function(*args)
        cog = SimpleNamespace(arencup_store=store, _identity_call=call,
            bot=SimpleNamespace(guilds=[SimpleNamespace(id=1)], get_guild=Mock(return_value=object()), cog_disabled_in_guild=AsyncMock(return_value=False)),
            arencup=SimpleNamespace(poll=AsyncMock(side_effect=RuntimeError("private HTTP body"))))
        await self.worker(cog)
        store.schedule.assert_called_once_with(1, 2, False)

    async def test_no_external_work_when_nothing_is_enabled(self):
        store = SimpleNamespace(uncaptured_games=Mock(return_value=[]), work_items=Mock(return_value=[]))
        async def call(function, *args):
            return function(*args)
        cog = SimpleNamespace(arencup_store=store, _identity_call=call, bot=SimpleNamespace(guilds=[]), arencup=SimpleNamespace(poll=AsyncMock()))
        await self.worker(cog)
        cog.arencup.poll.assert_not_awaited()

    async def test_only_owner_can_authorize_organization(self):
        authorize = load_method("arencup_authorize", {"_": lambda value: value})
        guild = SimpleNamespace(id=1)
        cog = SimpleNamespace(_require_guild=AsyncMock(return_value=guild), _reply=AsyncMock(),
            bot=SimpleNamespace(owner_ids={99}), arencup_client=SimpleNamespace(verify_scope=AsyncMock()),
            _identity_call=AsyncMock())
        ctx = SimpleNamespace(author=SimpleNamespace(id=10), defer=AsyncMock())
        await authorize(cog, ctx, "other-organization")
        cog.arencup_client.verify_scope.assert_not_awaited()
        cog._identity_call.assert_not_awaited()
        self.assertIn("owner", cog._reply.await_args.args[1])

    async def test_captain_links_are_delivered_only_to_each_captain(self):
        class Embed:
            def __init__(self, **kwargs):
                self.content = kwargs
        self.worker.__globals__["discord"].Embed = Embed
        a = SimpleNamespace(id=10, send=AsyncMock())
        b = SimpleNamespace(id=20, send=AsyncMock())
        channel = SimpleNamespace(send=AsyncMock())
        guild = SimpleNamespace(id=1, get_member=lambda uid: {10: a, 20: b}.get(uid), get_channel=lambda uid: channel)
        store = SimpleNamespace(uncaptured_games=Mock(return_value=[]),
            work_items=Mock(return_value=[{"guild_id": 1, "game_id": 2, "state": "created"}]),
            get=Mock(return_value={"state": "created", "captain_a": 10, "captain_b": 20,
                "delivered_a": 0, "delivered_b": 0, "delivered_spectator": 0}),
            local_result=Mock(return_value={"status": "playing", "blue_side": "a"}),
            refresh_captains=Mock(return_value={"captain_a": 10, "captain_b": 20}),
            public_channel=Mock(return_value=4), mark_delivered=Mock(), schedule=Mock())
        async def call(function, *args):
            return function(*args)
        async def link(guild_id, game_id, user_id, role):
            return f"https://example.test/{role}"
        cog = SimpleNamespace(arencup_store=store, _identity_call=call,
            bot=SimpleNamespace(guilds=[guild], get_guild=Mock(return_value=guild), cog_disabled_in_guild=AsyncMock(return_value=False)),
            arencup=SimpleNamespace(poll=AsyncMock(return_value=True), role_link=AsyncMock(side_effect=link)))
        await self.worker(cog)
        self.assertIn("blue_captain", a.send.await_args.args[0])
        self.assertNotIn("red_captain", a.send.await_args.args[0])
        self.assertIn("red_captain", b.send.await_args.args[0])
        embed = channel.send.await_args.kwargs["embed"]
        self.assertIn("spectator", embed.content["description"])
        self.assertNotIn("captain", embed.content["description"])
        store.schedule.assert_called_once_with(1, 2, True, None, None)
