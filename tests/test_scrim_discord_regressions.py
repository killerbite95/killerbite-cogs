"""Synthetic SQLite and Discord interaction regressions for Scrim commands."""
import ast
import asyncio
import logging
import sqlite3
import tempfile
import unittest
from collections import defaultdict
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_scrims_legacy import load_method
from test_scrim_namespaces import parse_id
from test_training_store import module as training


class HTTPException(Exception):
    pass


class NotFound(HTTPException):
    pass


class Embed:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


DISCORD = SimpleNamespace(HTTPException=HTTPException, NotFound=NotFound, Embed=Embed,
                          ChannelType=SimpleNamespace(private_thread="private"))
LOG = logging.getLogger("test.scrim_regressions")
GLOBALS = {"_": lambda text: text, "discord": DISCORD, "TrainingError": training.TrainingError,
           "sqlite3": sqlite3, "log": LOG, "COLOR_TEAM": 1, "_publication_id": parse_id}


class ScrimDiscordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = training.TrainingStore(Path(tmp.name) / "test.db")
        self.store.initialize()
        self.post_id = self.store.create_post(1, 10, 4, 9999999999, {"side": "open", "looks_for": "open"}, now=1)
        self.store.set_post_message(1, self.post_id, 42)
        self.message = SimpleNamespace(delete=AsyncMock(), edit=AsyncMock())
        self.channel = SimpleNamespace(fetch_message=AsyncMock(return_value=self.message))
        self.guild = SimpleNamespace(id=1, get_channel=lambda channel_id: self.channel, get_thread=lambda channel_id: None)
        self.ctx = SimpleNamespace(author=SimpleNamespace(id=10), defer=AsyncMock())
        async def call(function, *args):
            return function(*args)
        self.cog = SimpleNamespace(_require_guild=AsyncMock(return_value=self.guild), _reply=AsyncMock(),
                                   _identity_call=call, training=self.store, _board_locks=defaultdict(asyncio.Lock),
                                   bot=SimpleNamespace(is_mod=AsyncMock(return_value=False)))
        sync = load_method("_sync_closed_training_post", GLOBALS)
        self.cog._sync_closed_training_post = sync.__get__(self.cog)
        self.cancel = load_method("training_cancel", GLOBALS)

    async def test_cancel_deletes_publication(self):
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "cancelled")
        self.message.delete.assert_awaited_once()
        self.message.edit.assert_not_awaited()
        self.cog._reply.assert_awaited_once()

    async def test_cancel_edits_without_controls_when_delete_fails(self):
        self.message.delete.side_effect = HTTPException("test")
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "cancelled")
        self.assertIsNone(self.message.edit.await_args.kwargs["view"])
        self.assertIn("Cancelled", self.message.edit.await_args.kwargs["embed"].description)
        self.assertNotIn("could not be updated", self.cog._reply.await_args.args[1])

    async def test_cancel_reports_visual_failure_without_undoing_database(self):
        self.message.delete.side_effect = HTTPException("test")
        self.message.edit.side_effect = HTTPException("test")
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "cancelled")
        self.assertIn("public message could not be updated", self.cog._reply.await_args.args[1])

    async def test_already_matched_reports_visual_failure(self):
        with self.store.transaction() as db:
            db.execute("UPDATE training_posts SET status='matched' WHERE id=?", (self.post_id,))
        self.message.edit.side_effect = HTTPException("test")
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "matched")
        self.assertIn("Matched", self.cog._reply.await_args.args[1])
        self.assertIn("public message could not be updated", self.cog._reply.await_args.args[1])

    async def test_missing_public_message_is_already_reconciled(self):
        self.channel.fetch_message.side_effect = NotFound("test")
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "cancelled")
        self.assertNotIn("could not be updated", self.cog._reply.await_args.args[1])

    async def test_existing_terminal_states_are_reconciled(self):
        for state in ("cancelled", "matched", "expired"):
            with self.subTest(state=state):
                with self.store.transaction() as db:
                    db.execute("UPDATE training_posts SET status=? WHERE id=?", (state, self.post_id))
                self.message.delete.reset_mock()
                self.message.edit.reset_mock()
                await self.cancel(self.cog, self.ctx, "S-1")
                self.assertIn(state.title(), self.cog._reply.await_args.args[1])
                if state == "cancelled":
                    self.message.delete.assert_awaited_once()
                else:
                    self.message.delete.assert_not_awaited()
                    self.assertIsNone(self.message.edit.await_args.kwargs["view"])
                    self.assertIn(state.title(), self.message.edit.await_args.kwargs["embed"].description)

    async def test_unauthorized_cannot_change_or_remove_open_post(self):
        self.ctx.author.id = 99
        with self.assertLogs(LOG, level="WARNING") as captured:
            await self.cancel(self.cog, self.ctx, "S-1")
        self.assertIn("reason=not-authorized", captured.output[0])
        self.assertEqual(self.store.get_post(1, 1)["status"], "open")
        self.message.delete.assert_not_awaited()
        self.message.edit.assert_not_awaited()
        self.assertIn("Only the author", self.cog._reply.await_args.args[1])

    async def test_database_failure_is_not_reported_as_closed(self):
        async def fail(*args):
            raise sqlite3.OperationalError("sensitive internals")
        self.cog._identity_call = fail
        with self.assertLogs(LOG, level="ERROR") as captured:
            await self.cancel(self.cog, self.ctx, "S-1")
        self.assertIn("OperationalError", captured.output[0])
        self.assertNotIn("sensitive internals", captured.output[0])
        self.assertIn("Could not cancel", self.cog._reply.await_args.args[1])

    async def test_strict_followup_answers_permission_and_discord_errors(self):
        class View:
            pass
        async def strict_send(**kwargs):
            if "view" in kwargs and not isinstance(kwargs["view"], View):
                raise TypeError("invalid view")
            if "embed" in kwargs and kwargs["embed"] is None:
                raise TypeError("invalid embed")
        response = AsyncMock(side_effect=strict_send)
        self.ctx.interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True), followup=SimpleNamespace(send=response))
        self.cog._reply = load_method("_reply", {"discord": SimpleNamespace(ui=SimpleNamespace(View=View))}).__get__(self.cog)
        self.ctx.author.id = 99
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertIn("Only the author", response.await_args.kwargs["content"])
        self.ctx.author.id = 10
        self.message.delete.side_effect = HTTPException("test")
        self.message.edit.side_effect = HTTPException("test")
        await self.cancel(self.cog, self.ctx, "S-1")
        self.assertIn("public message could not be updated", response.await_args.kwargs["content"])
        self.assertEqual(response.await_count, 2)


class ThreadCommandTests(unittest.IsolatedAsyncioTestCase):
    def wrapper(self):
        path = Path(__file__).resolve().parents[1] / "scrims_lol" / "scrims_lol.py"
        root = ast.parse(path.read_text(encoding="utf-8"))
        node = next(n for n in root.body if isinstance(n, ast.FunctionDef) and n.name == "_training_thread_command")
        scope = {"wraps": wraps, "discord": DISCORD, "_": lambda text: text, "log": LOG}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), "exec"), scope)
        return scope["_training_thread_command"]

    async def test_all_thread_commands_reject_public_and_dm_without_deferring(self):
        path = Path(__file__).resolve().parents[1] / "scrims_lol" / "scrims_lol.py"
        root = ast.parse(path.read_text(encoding="utf-8"))
        cog_class = next(n for n in root.body if isinstance(n, ast.ClassDef) and n.name == "ScrimsLoL")
        names = {"training_finish", "training_panel", "training_slot", "training_blue", "training_clear", "training_prepare", "training_action", "training_history", "training_correct", "training_result", "training_void", "training_pending", "training_photo", "training_stats"}
        decorated = {n.name for n in cog_class.body if isinstance(n, ast.AsyncFunctionDef) and any(isinstance(d, ast.Name) and d.id == "_training_thread_command" for d in n.decorator_list)}
        self.assertTrue(names <= decorated)
        cog = SimpleNamespace(_reply=AsyncMock())
        callback = AsyncMock()
        guarded = self.wrapper()(callback)
        for guild, channel in ((None, None), (SimpleNamespace(id=1), SimpleNamespace(type="public"))):
            ctx = SimpleNamespace(guild=guild, channel=channel, defer=AsyncMock())
            await guarded(cog, ctx)
            ctx.defer.assert_not_awaited()
            self.assertIn("private Scrim thread", cog._reply.await_args.args[1])
        callback.assert_not_awaited()

    async def test_unexpected_error_after_defer_receives_reply(self):
        async def failing(cog, ctx):
            await ctx.defer(ephemeral=True)
            raise RuntimeError("sensitive internals")
        guarded = self.wrapper()(failing)
        cog = SimpleNamespace(_reply=AsyncMock())
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(type="private"), defer=AsyncMock())
        with self.assertLogs(LOG, level="ERROR") as captured:
            await guarded(cog, ctx)
        ctx.defer.assert_awaited_once()
        cog._reply.assert_awaited_once()
        self.assertNotIn("sensitive internals", captured.output[0])

    async def test_private_thread_without_encounter_answers_all_commands(self):
        globals_ = dict(GLOBALS, MatchError=type("MatchError", (ValueError,), {}))
        methods = (("training_finish", (), {}), ("training_panel", (), {}),
                   ("training_slot", ("top", SimpleNamespace(bot=False)), {}),
                   ("training_blue", ("a",), {}), ("training_clear", ("top",), {}),
                   ("training_prepare", (), {}), ("training_action", ("start",), {}),
                   ("training_history", (), {}), ("training_correct", (1, "a"), {"reason": "test"}),
                   ("training_result", ("a",), {}), ("training_void", (), {"reason": "test"}),
                   ("training_pending", (), {}), ("training_photo", (1,), {}),
                   ("training_stats", (1, "a", "top", 1, 1, 1, 1, 1), {}))
        for name, args, kwargs in methods:
            with self.subTest(command=name):
                cog = SimpleNamespace(_training_current=AsyncMock(side_effect=training.TrainingError("Use this in the private Scrim thread.")),
                                      _reply=AsyncMock())
                ctx = SimpleNamespace(defer=AsyncMock(), guild=SimpleNamespace(id=1), channel=SimpleNamespace(type="private"))
                await load_method(name, globals_)(cog, ctx, *args, **kwargs)
                ctx.defer.assert_awaited_once()
                self.assertIn("private Scrim thread", cog._reply.await_args.args[1])

    async def test_other_encounter_game_cannot_be_corrected(self):
        globals_ = dict(GLOBALS, MatchError=type("MatchError", (ValueError,), {}))
        method = load_method("training_correct", globals_)
        history, staff_result = object(), object()
        calls = []
        async def call(function, *args):
            calls.append(function)
            return [{"id": 2}] if function is history else None
        cog = SimpleNamespace(_training_current=AsyncMock(return_value=({"id": 7}, None)),
                              _identity_call=call, training=SimpleNamespace(history=history),
                              matches=SimpleNamespace(staff_result=staff_result),
                              bot=SimpleNamespace(is_mod=AsyncMock(return_value=True)), _reply=AsyncMock())
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=SimpleNamespace(id=10), defer=AsyncMock())
        await method(cog, ctx, 3, "a", reason="test")
        self.assertNotIn(staff_result, calls)
        self.assertIn("Game not found", cog._reply.await_args.args[1])

    async def test_reply_uses_followup_after_defer(self):
        class View:
            pass
        class LayoutView:
            pass
        discord = SimpleNamespace(ui=SimpleNamespace(View=View, LayoutView=LayoutView))
        reply = load_method("_reply", {"discord": discord})
        async def strict_send(**kwargs):
            if "view" in kwargs and not isinstance(kwargs["view"], (View, LayoutView)):
                raise TypeError("invalid view")
            if "embed" in kwargs and kwargs["embed"] is None:
                raise TypeError("invalid embed")
        interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True), followup=SimpleNamespace(send=AsyncMock(side_effect=strict_send)))
        ctx = SimpleNamespace(interaction=interaction, send=AsyncMock())
        await reply(None, ctx, "test")
        self.assertNotIn("view", interaction.followup.send.await_args.kwargs)
        self.assertNotIn("embed", interaction.followup.send.await_args.kwargs)
        embed, view = object(), View()
        await reply(None, ctx, "test", embed=embed)
        self.assertIs(interaction.followup.send.await_args.kwargs["embed"], embed)
        await reply(None, ctx, "test", view=view)
        self.assertIs(interaction.followup.send.await_args.kwargs["view"], view)
        layout = LayoutView()
        await reply(None, ctx, "test", view=layout)
        self.assertIs(interaction.followup.send.await_args.kwargs["view"], layout)
        await reply(None, ctx, "test", view=object())
        self.assertNotIn("view", interaction.followup.send.await_args.kwargs)
        ctx.send.assert_not_awaited()

    async def test_reply_preserves_prefix_send_arguments(self):
        reply = load_method("_reply", {"PRIVATE_DELETE_AFTER": 20})
        ctx = SimpleNamespace(interaction=None, send=AsyncMock())
        await reply(None, ctx, "test")
        ctx.send.assert_awaited_once_with("test", embed=None, view=None, delete_after=20)

    async def test_missing_post_returns_strict_deferred_followup(self):
        class View:
            pass
        reply = load_method("_reply", {"discord": SimpleNamespace(ui=SimpleNamespace(View=View))})
        async def strict_send(**kwargs):
            if "view" in kwargs and not isinstance(kwargs["view"], View):
                raise TypeError("invalid view")
            if "embed" in kwargs and kwargs["embed"] is None:
                raise TypeError("invalid embed")
        interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True), followup=SimpleNamespace(send=AsyncMock(side_effect=strict_send)))
        ctx = SimpleNamespace(interaction=interaction, author=SimpleNamespace(id=10), defer=AsyncMock(), send=AsyncMock())
        async def call(function, *args):
            raise training.TrainingError("Publication not found")
        cog = SimpleNamespace(_require_guild=AsyncMock(return_value=SimpleNamespace(id=1)), _identity_call=call,
                              training=SimpleNamespace(cancel_post=object(), get_post=object()),
                              bot=SimpleNamespace(is_mod=AsyncMock(return_value=False)))
        cog._reply = reply.__get__(cog)
        await load_method("training_cancel", GLOBALS)(cog, ctx, "S-3")
        ctx.defer.assert_awaited_once()
        self.assertEqual(interaction.followup.send.await_args.kwargs["content"], "Scrim publication not found.")
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
