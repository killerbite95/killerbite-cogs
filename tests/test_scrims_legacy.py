"""Exercise legacy lifecycle methods without importing Red or Discord."""
import ast
import asyncio
import copy
import logging
import time
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


def load_method(name, globals_):
    source = (Path(__file__).resolve().parents[1] / "scrims_lol" / "scrims_lol.py").read_text(encoding="utf-8")
    root = ast.parse(source)
    cog = next(node for node in root.body if isinstance(node, ast.ClassDef) and node.name == "ScrimsLoL")
    method = copy.deepcopy(next(node for node in cog.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name))
    method.decorator_list = []
    method.returns = None
    for argument in method.args.args + method.args.kwonlyargs:
        argument.annotation = None
    module = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    exec(compile(module, "legacy_method", "exec"), globals_)
    return globals_[name]


class ConfigValue:
    def __init__(self, value):
        self.value = value

    async def __call__(self):
        return copy.deepcopy(self.value)

    async def set(self, value):
        self.value = copy.deepcopy(value)


class LegacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_credentials_command_checks_owner_and_removes_only_selected_token(self):
        globals_ = {"_": lambda text: text, "CREDENTIAL_SERVICES": {"nan": "nan", "arencup": "arencup_draft"}, "CredentialModal": lambda *args: args}
        command = load_method("scrims_credentials", globals_)
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=False), remove_shared_api_tokens=AsyncMock())
        cog = SimpleNamespace(bot=bot, _reply=AsyncMock())
        interaction = SimpleNamespace(response=SimpleNamespace(send_modal=AsyncMock()))
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), interaction=interaction)
        await command(cog, ctx, "nan", "remove")
        bot.remove_shared_api_tokens.assert_not_awaited()
        bot.is_owner.return_value = True
        await command(cog, ctx, "arencup", "remove")
        bot.remove_shared_api_tokens.assert_awaited_once_with("arencup_draft", "api_key")
        await command(cog, ctx, "nan", "set")
        interaction.response.send_modal.assert_awaited_once()

    def test_float_defaults_in_command_signatures_are_floats(self):
        source = (Path(__file__).resolve().parents[1] / "scrims_lol" / "scrims_lol.py").read_text(encoding="utf-8")
        cog = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == "ScrimsLoL")
        for method in (node for node in cog.body if isinstance(node, ast.AsyncFunctionDef) and node.decorator_list):
            positional = method.args.posonlyargs + method.args.args
            pairs = list(zip(positional[-len(method.args.defaults):], method.args.defaults)) if method.args.defaults else []
            pairs += [(arg, default) for arg, default in zip(method.args.kwonlyargs, method.args.kw_defaults) if default is not None]
            for arg, default in pairs:
                if isinstance(arg.annotation, ast.Name) and arg.annotation.id == "float" and isinstance(default, ast.Constant):
                    with self.subTest(command=method.name, parameter=arg.arg):
                        self.assertIs(type(default.value), float)

    def test_translation_decorator_remains_on_cog(self):
        source = (Path(__file__).resolve().parents[1] / "scrims_lol" / "scrims_lol.py").read_text(encoding="utf-8")
        root = ast.parse(source)
        cog = next(node for node in root.body if isinstance(node, ast.ClassDef) and node.name == "ScrimsLoL")
        self.assertTrue(any(isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name) and decorator.func.id == "cog_i18n" for decorator in cog.decorator_list))

    async def test_team_roster_shared_rules_and_staff_audit(self):
        method = load_method("_change_team_roster", {"time": time, "MEMBERSHIP_ROLES": ("player", "sub"), "MAX_MEMBERS": 15})
        data = ConfigValue({"1": {"name": "Team", "captain_id": 10, "members": {"10": "captain"}}})
        guild = SimpleNamespace(id=1)
        def find(teams, uid):
            return next(((key, team) for key, team in teams.items() if str(uid) in team.get("members", {})), None)
        cog = SimpleNamespace(_locks=defaultdict(asyncio.Lock), config=SimpleNamespace(guild=lambda g: SimpleNamespace(teams=data)), _find_by_user=find)
        member = SimpleNamespace(id=20, bot=False)
        await method(cog, guild, "1", 10, member, "add", "sub")
        with self.assertRaises(ValueError):
            await method(cog, guild, "1", 20, SimpleNamespace(id=30, bot=False), "add")
        await method(cog, guild, "1", 99, member, "transfer", staff=True)
        self.assertEqual(data.value["1"]["captain_id"], 20)
        self.assertEqual(data.value["1"]["members"]["10"], "player")
        self.assertEqual(data.value["1"]["management_log"][-1]["actor_id"], 99)
        with self.assertRaises(ValueError):
            await method(cog, guild, "1", 99, member, "remove", staff=True)

    async def test_staff_team_create_and_delete_preserve_audit(self):
        globals_ = {"_clean": lambda text: text.strip(), "time": time, "MAX_TEAM_NAME": 32, "MAX_TEAM_TAG": 8}
        create = load_method("_create_team", globals_)
        delete = load_method("_delete_team", {})
        teams, next_id = ConfigValue({}), ConfigValue(1)
        guild = SimpleNamespace(id=1)
        conf = SimpleNamespace(teams=teams, next_team_id=next_id)
        def find_user(rows, uid):
            return next(((key, t) for key, t in rows.items() if str(uid) in t.get("members", {})), None)
        cog = SimpleNamespace(_locks=defaultdict(asyncio.Lock), config=SimpleNamespace(guild=lambda g: conf),
                              _find_by_user=find_user, _find_by_name=lambda rows, name: None,
                              _find_by_tag=lambda rows, tag: None, moderation=SimpleNamespace(record_action=object()),
                              _identity_call=AsyncMock())
        team = await create(cog, guild, SimpleNamespace(id=10, bot=False), "Team", "T", 99, True)
        self.assertEqual(team["management_log"][0]["actor_id"], 99)
        self.assertEqual(next_id.value, 2)
        await delete(cog, guild, "1", 99, True)
        self.assertEqual(teams.value, {})
        self.assertEqual(cog._identity_call.await_count, 2)

    async def test_staff_identity_action_uses_shared_store_and_actor(self):
        method = load_method("_identity_staff_action", {})
        identity = SimpleNamespace(rename_account=object(), list_profile=object())
        calls = []
        async def call(function, *args):
            calls.append((function, args))
            return {"accounts": []} if function is identity.list_profile else None
        invalidations = []
        cog = SimpleNamespace(identity=identity, _identity_call=call, _invalidate_identity_views=lambda uid, gid: invalidations.append((uid, gid)))
        await method(cog, 1, 2, 99, "rename", 7, "New#EUW")
        self.assertEqual(invalidations, [(2, 1)])
        self.assertEqual(calls[0], (identity.rename_account, (1, 2, 7, "New#EUW", 99)))
    async def test_expiry_takes_guild_lock_before_read_and_write(self):
        method = load_method("_sweep_scrims", {"time": time, "GRACE_SECONDS": 10800})
        data = ConfigValue({"1": {"status": "open", "start": 1}, "2": {"status": "closed", "start": 1}})
        guild = SimpleNamespace(id=1)
        locks = defaultdict(asyncio.Lock)
        cog = SimpleNamespace(_locks=locks, config=SimpleNamespace(guild=lambda g: SimpleNamespace(scrims=data)), _refresh_board=AsyncMock())
        await locks[1].acquire()
        task = asyncio.create_task(method(cog, guild))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        data.value["2"]["score"] = {"us": 2, "them": 1}
        locks[1].release()
        self.assertTrue(await task)
        self.assertEqual(data.value["1"]["status"], "expired")
        self.assertEqual(data.value["2"]["score"], {"us": 2, "them": 1})
        cog._refresh_board.assert_awaited_once()

    async def test_private_thread_failure_never_creates_public_thread(self):
        class HTTPException(Exception):
            pass
        discord = SimpleNamespace(Forbidden=HTTPException, HTTPException=HTTPException, ChannelType=SimpleNamespace(private_thread="private", public_thread="public"))
        method = load_method("_open_thread", {"discord": discord, "log": logging.getLogger("test"), "Optional": object})
        channel = SimpleNamespace(create_thread=AsyncMock(side_effect=HTTPException()))
        guild = SimpleNamespace(get_channel=lambda channel_id: channel)
        scrim = {"id": 1, "channel_id": 9, "side": {"label": "A"}, "rival": {"label": "B"}}
        result = await method(SimpleNamespace(), guild, scrim)
        self.assertIsNone(result)
        channel.create_thread.assert_awaited_once()
        self.assertEqual(channel.create_thread.await_args.kwargs["type"], "private")

    async def test_thread_created_after_close_is_archived_not_attached(self):
        method = load_method("_attach_thread", {})
        data = ConfigValue({"1": {"id": 1, "status": "closed"}})
        guild = SimpleNamespace(id=1)
        cog = SimpleNamespace(_locks=defaultdict(asyncio.Lock),
                              config=SimpleNamespace(guild=lambda g: SimpleNamespace(scrims=data)),
                              _open_thread=AsyncMock(return_value=123), _archive_thread=AsyncMock())
        self.assertFalse(await method(cog, guild, {"id": 1}))
        self.assertNotIn("thread_id", data.value["1"])
        cog._archive_thread.assert_awaited_once_with(guild, {"thread_id": 123})

    async def test_thread_attaches_to_still_matched_scrim(self):
        method = load_method("_attach_thread", {})
        data = ConfigValue({"1": {"id": 1, "status": "matched"}})
        guild = SimpleNamespace(id=1)
        cog = SimpleNamespace(_locks=defaultdict(asyncio.Lock),
                              config=SimpleNamespace(guild=lambda g: SimpleNamespace(scrims=data)),
                              _open_thread=AsyncMock(return_value=123), _archive_thread=AsyncMock())
        self.assertTrue(await method(cog, guild, {"id": 1}))
        self.assertEqual(data.value["1"]["thread_id"], 123)
        cog._archive_thread.assert_not_awaited()

    async def test_old_captain_cannot_add_after_transfer(self):
        method = load_method("scrims_team_add", {"_": lambda text: text, "MEMBERSHIP_ROLES": ("player", "sub")})
        teams = ConfigValue({"1": {"captain_id": 9, "members": {"9": "captain"}}})
        guild = SimpleNamespace(id=1)
        ctx = SimpleNamespace(author=SimpleNamespace(id=2))
        member = SimpleNamespace(id=3, bot=False)
        cog = SimpleNamespace(_require_guild=AsyncMock(return_value=guild),
                              _captain_team=AsyncMock(return_value=("1", {})),
                              _locks=defaultdict(asyncio.Lock),
                              config=SimpleNamespace(guild=lambda g: SimpleNamespace(teams=teams)),
                              _reply=AsyncMock())
        cog._change_team_roster = load_method("_change_team_roster", {"time": time, "MEMBERSHIP_ROLES": ("player", "sub"), "MAX_MEMBERS": 15}).__get__(cog)
        await method(cog, ctx, member, "player")
        self.assertNotIn("3", teams.value["1"]["members"])
        self.assertIn("Only the captain", cog._reply.await_args.args[1])

    async def test_refresh_reads_current_state_not_stale_argument(self):
        class HTTPException(Exception):
            pass
        method = load_method("_refresh_board", {"discord": SimpleNamespace(HTTPException=HTTPException), "log": logging.getLogger("test")})
        message = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
        guild = SimpleNamespace(id=1, get_channel=lambda channel_id: channel)
        current = {"id": 1, "status": "closed", "channel_id": 9, "message_id": 10}
        cog = SimpleNamespace(_board_locks=defaultdict(asyncio.Lock), _get_scrim=AsyncMock(return_value=current),
                              _scrim_embed=lambda guild, item: item["status"], _board_view=lambda item: None)
        await method(cog, guild, {"id": 1, "status": "open"})
        self.assertEqual(message.edit.await_args.kwargs["embed"], "closed")

    async def test_photo_does_not_fall_back_to_public_channel(self):
        discord = SimpleNamespace(ChannelType=SimpleNamespace(private_thread="private"))
        method = load_method("scrims_photo", {"_": lambda text: text, "_clean": lambda text: text, "discord": discord})
        public = SimpleNamespace(type="public", send=AsyncMock())
        guild = SimpleNamespace(get_thread=lambda thread_id: public, get_channel=lambda channel_id: public)
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), message=None, defer=AsyncMock())
        cog = SimpleNamespace(_require_guild=AsyncMock(return_value=guild), _get_scrim=AsyncMock(return_value={"thread_id": 1}),
                              can_manage=AsyncMock(return_value=True), _reply=AsyncMock(), _legacy_publication_id=AsyncMock(return_value=1))
        await method(cog, ctx, 1, 1, "https://example.com/image.png")
        public.send.assert_not_awaited()
        self.assertIn("No private scrim thread", cog._reply.await_args.args[1])

    async def test_training_current_rejects_non_encounter_thread(self):
        class TrainingError(ValueError):
            pass
        method = load_method("_training_current", {"TrainingError": TrainingError, "discord": SimpleNamespace(ChannelType=SimpleNamespace(private_thread="private"))})
        cog = SimpleNamespace(training=SimpleNamespace(encounter_by_thread=object()), _identity_call=AsyncMock(return_value=None))
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2, type="private"))
        with self.assertRaises(TrainingError):
            await method(cog, ctx)

    async def test_training_button_rejects_old_game_control(self):
        class TrainingError(ValueError):
            pass
        import sqlite3
        method = load_method("training_button", {"TrainingError": TrainingError, "sqlite3": sqlite3, "_": lambda text: text})
        encounter = {"id": 8}
        game = {"id": 22}
        cog = SimpleNamespace(_training_current=AsyncMock(return_value=(encounter, game)),
                              training=SimpleNamespace(get_control=object()),
                              _identity_call=AsyncMock(return_value={"encounter_id": 8, "game_id": 21}))
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=2),
                                      message=SimpleNamespace(id=3), followup=SimpleNamespace(send=AsyncMock()))
        await method(cog, interaction, "start")
        self.assertIn("outdated", interaction.followup.send.await_args.args[0])
        cog._identity_call.assert_awaited_once()

    async def test_training_button_rejects_missing_proposal_binding(self):
        class TrainingError(ValueError):
            pass
        import sqlite3
        method = load_method("training_button", {"TrainingError": TrainingError, "sqlite3": sqlite3, "_": lambda text: text})
        cog = SimpleNamespace(_training_current=AsyncMock(return_value=({"id": 8}, {"id": 22})),
                              training=SimpleNamespace(get_control=object()),
                              _identity_call=AsyncMock(return_value={"encounter_id": 8, "game_id": 22, "proposal_id": None}))
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=2),
                                      message=SimpleNamespace(id=3), followup=SimpleNamespace(send=AsyncMock()))
        await method(cog, interaction, "accept")
        self.assertIn("outdated", interaction.followup.send.await_args.args[0])
