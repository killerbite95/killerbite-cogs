"""Exercise the independent cog using local Red/Discord doubles and SQLite."""
import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_identity_panel import FakeItem, FakeView, FakeModal, FakeEmbed, button


def decorate(*args, **kwargs):
    def apply(function):
        return function
    return apply


def group(*args, **kwargs):
    def apply(function):
        function.command = decorate
        return function
    return apply


class Cog:
    @staticmethod
    def listener():
        return decorate()


class Config:
    @classmethod
    def get_conf(cls, *args, **kwargs):
        instance = cls()
        instance.identifier = kwargs["identifier"]
        return instance

    def register_guild(self, **kwargs):
        pass


class CogLoadError(Exception):
    pass


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self.cleanup)
        self.root = Path(self.tmp.name)
        discord = types.ModuleType("discord")
        discord.ui = SimpleNamespace(View=FakeView, Select=FakeItem, UserSelect=FakeItem, Modal=FakeModal, TextInput=FakeItem, button=button)
        discord.ButtonStyle = SimpleNamespace(success=1, secondary=2, primary=3, danger=4)
        discord.SelectOption, discord.Embed = FakeItem, FakeEmbed
        discord.Color = discord.Colour = SimpleNamespace(from_rgb=lambda *args: 1, blurple=lambda: 1, gold=lambda: 1, green=lambda: 1, dark_grey=lambda: 1)
        discord.HTTPException = type("HTTPException", (Exception,), {})
        discord.NotFound = type("NotFound", (discord.HTTPException,), {})
        discord.ChannelType = SimpleNamespace(private_thread="private")
        discord.utils = SimpleNamespace(escape_markdown=lambda value: value)
        discord.app_commands = SimpleNamespace(choices=decorate, rename=decorate, describe=decorate, Choice=FakeItem)
        redbot = types.ModuleType("redbot")
        core = types.ModuleType("redbot.core")
        core.Config = Config
        core.commands = SimpleNamespace(Cog=Cog, Context=object, hybrid_group=group, group=group)
        core.errors = SimpleNamespace(CogLoadError=CogLoadError)
        bot_module = types.ModuleType("redbot.core.bot")
        bot_module.Red = object
        data = types.ModuleType("redbot.core.data_manager")
        def cog_data_path(cog=None, *, raw_name=None):
            path = self.root / (raw_name or type(cog).__name__)
            path.mkdir(parents=True, exist_ok=True)
            return path
        data.cog_data_path = cog_data_path
        i18n = types.ModuleType("redbot.core.i18n")
        i18n.Translator = lambda *args: lambda text: text
        i18n.cog_i18n = lambda translator: lambda cls: cls
        utils = types.ModuleType("redbot.core.utils")
        utils.get_end_user_data_statement = lambda path: "test"
        self.modules = patch.dict(sys.modules, {"discord": discord, "redbot": redbot, "redbot.core": core,
                                               "redbot.core.bot": bot_module, "redbot.core.data_manager": data,
                                               "redbot.core.i18n": i18n, "redbot.core.utils": utils})
        self.modules.start()
        for key in list(sys.modules):
            if key == "inhouses_lol" or key.startswith("inhouses_lol."):
                del sys.modules[key]
        self.package = importlib.import_module("inhouses_lol")
        self.cog = None
        self.event = asyncio.Event()
        self.handler = SimpleNamespace(add_third_party=unittest.mock.Mock())
        dashboard = SimpleNamespace(rpc=SimpleNamespace(third_parties_handler=self.handler))
        async def add_cog(cog):
            await cog.cog_load()
            self.cog = cog
        self.bot = SimpleNamespace(get_cog=lambda name: dashboard if name == "Dashboard" else None,
                                   get_command=lambda name: None, add_cog=add_cog,
                                   add_view=lambda view: None, wait_until_ready=self.event.wait,
                                   guilds=[], owner_ids={99})

    async def cleanup(self):
        if self.cog:
            tasks = [task for task in (self.cog._recovery_task, self.cog._icon_task) if task]
            self.cog.cog_unload()
            await asyncio.gather(*tasks, return_exceptions=True)
        for key in list(sys.modules):
            if key == "inhouses_lol" or key.startswith("inhouses_lol."):
                del sys.modules[key]
        self.modules.stop()
        self.tmp.cleanup()

    async def test_setup_loads_clean_and_registers_only_inhouse(self):
        await self.package.setup(self.bot)
        self.assertIsNotNone(self.cog)
        self.assertTrue((self.root / "Inhouses" / "inhouses_lol.sqlite3").is_file())
        self.assertTrue((self.root / "InhousesGlobal" / "nan_global.sqlite3").is_file())
        self.assertNotEqual(self.cog.config.identifier, 0x5C21A0B1)
        self.assertTrue(hasattr(self.cog, "inhouse"))
        self.assertFalse(hasattr(self.cog, "scrims"))
        self.assertFalse(any(name == "scrims_lol" or name.startswith("scrims_lol.") for name in sys.modules))
        await self.cog.on_dashboard_cog_add(self.bot.get_cog("Dashboard"))
        self.handler.add_third_party.assert_called_once_with(self.cog)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view','index','trigger')")]
            self.assertNotIn('scrims', [r[1] for r in db.execute('PRAGMA table_info(nan_config)')])
            self.assertNotIn('scrims_enabled', [r[1] for r in db.execute('PRAGMA table_info(arencup_config)')])
        self.assertFalse([name for name in names if name.startswith('training_')])

    async def test_deferred_reply_uses_only_present_keyword_arguments(self):
        await self.package.setup(self.bot)
        calls = []
        async def strict_send(**kwargs):
            self.assertTrue(all(value is not None for value in kwargs.values()))
            calls.append(kwargs)
        ctx = SimpleNamespace(interaction=SimpleNamespace(response=SimpleNamespace(is_done=lambda: True),
                                                        followup=SimpleNamespace(send=strict_send)))
        for message in ('Permission denied', 'Scrim publication not found', 'Recoverable error'):
            await self.cog._reply(ctx, message)
        embed, view = FakeEmbed(), FakeView()
        await self.cog._reply(ctx, embed=embed, view=view)
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[-1], {'ephemeral': True, 'embed': embed, 'view': view})

    async def test_admin_commands_are_not_in_player_slash_group(self):
        import ast
        tree = ast.parse((Path(__file__).resolve().parents[1] / 'inhouses_lol' / 'inhouses.py').read_text(encoding='utf-8'))
        found = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute) and decorator.func.attr == 'command' and isinstance(decorator.func.value, ast.Name):
                        found[node.name] = decorator.func.value.id
        for name in ('setup', 'manage', 'dequeue', 'suspend', 'unsuspend', 'ranking_post', 'rating_scope', 'ranking_remove', 'rating_config', 'restore', 'void', 'correct'):
            self.assertEqual(found['inhouse_' + name], 'inhouseset')
        for name in ('list', 'join', 'leave', 'ready', 'profile', 'ranking', 'result', 'decision'):
            self.assertEqual(found['inhouse_' + name], 'inhouse')

    async def test_match_flow_and_mmr_survive_restart(self):
        await self.package.setup(self.bot)
        qid = self.cog.queues.create_queue(1, "Test", 10)
        for index, lane in enumerate(("top", "jungle", "mid", "adc", "support") * 2):
            self.cog.queues.join(1, qid, 100 + index, lane, now=10 + index)
        invite = self.cog.queues.invite(1, qid, 100, 101)
        self.cog.queues.respond_invite(1, invite, 101, True)
        rid = self.cog.queues.reserve(1, qid, now=50)
        reservation = self.cog.queues.get_reservation(1, rid)
        for player in reservation["players"]:
            outcome = self.cog.queues.ready(1, rid, player["user_id"], True, now=51)
        game_id = outcome["match_id"]
        self.cog.queues.set_lobby(1, rid, 987)
        lineup = self.cog.queues.get_reservation(1, rid)["players"]
        actor = next(p["user_id"] for p in lineup if p["side"] == "a")
        opponent = next(p["user_id"] for p in lineup if p["side"] == "b")
        event = self.cog.matches.report(1, game_id, actor, "a", now=60)
        self.cog.matches.respond(1, game_id, opponent, event, True, now=61)
        profile = self.cog.ratings.profile(1, actor, 0, 0)
        self.assertEqual(profile["games"], 1)
        from inhouses_lol.queue_store import QueueStore
        reopened = QueueStore(self.cog.identity.path, self.cog.matches.create_inhouse_in_transaction, self.cog.ratings, self.cog.moderation)
        self.assertEqual(reopened.get_reservation(1, rid)["lobby_thread_id"], 987)
        self.assertEqual(self.cog.matches.get_match(1, game_id)["winner"], "a")
        tasks = [self.cog._recovery_task, self.cog._icon_task]
        self.cog.cog_unload()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.package.setup(self.bot)
        self.assertEqual(self.cog.queues.get_reservation(1, rid)["lobby_thread_id"], 987)
        self.assertEqual(self.cog.matches.get_match(1, game_id)["winner"], "a")
        self.assertEqual(self.cog.ratings.profile(1, actor, 0, 0)["games"], 1)

    async def test_setup_migrates_existing_inhouse_and_excludes_scrim(self):
        import sqlite3
        from contextlib import closing
        from test_inhouses_migration import initialize
        source = self.root / "ScrimsLoL" / "identities.sqlite3"
        source.parent.mkdir(parents=True)
        initialize(source)
        with closing(sqlite3.connect(source)) as db:
            db.execute("INSERT INTO match_games(id,guild_id,number,status,blue_side,created_at,mode) VALUES(1,1,1,'playing','a',100,'inhouse')")
            db.execute("INSERT INTO match_games(id,guild_id,number,status,blue_side,created_at,mode) VALUES(2,1,1,'playing','a',100,'scrim')")
            db.execute("INSERT INTO inhouse_queues(guild_id,name,channel_id) VALUES(1,'Migrated',10)")
            db.execute("INSERT INTO nan_config(guild_id,enabled,scrims,inhouses) VALUES(1,1,1,1)")
            db.execute("INSERT INTO arencup_config(guild_id,organization_id,config_id,enabled,scrims_enabled,inhouse_enabled) VALUES(1,'org','config',1,1,1)")
            db.commit()
        before = source.read_bytes()
        await self.package.setup(self.bot)
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute("SELECT id,mode FROM match_games").fetchall(), [(1, "inhouse")])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inhouse_queues").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT enabled,inhouses FROM nan_config").fetchone(), (1, 1))
            self.assertEqual(db.execute("SELECT enabled,inhouse_enabled FROM arencup_config").fetchone(), (1, 1))
        self.assertEqual(before, source.read_bytes())
        tasks = [self.cog._recovery_task, self.cog._icon_task]
        self.cog.cog_unload()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.package.setup(self.bot)
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM match_games").fetchone()[0], 1)

    async def test_invalid_source_fails_before_views_and_tasks_start(self):
        import sqlite3
        from contextlib import closing
        from test_inhouses_migration import initialize
        source = self.root / "ScrimsLoL" / "identities.sqlite3"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"not a sqlite database")
        with self.assertRaises(Exception):
            await self.package.setup(self.bot)
        self.assertIsNone(self.cog)
        self.assertEqual(source.read_bytes(), b"not a sqlite database")
        source.unlink()
        initialize(source)
        with closing(sqlite3.connect(source)) as db:
            db.execute("INSERT INTO inhouse_queues(guild_id,name,channel_id) VALUES(1,'Retry',10)")
            db.commit()
        before = source.read_bytes()
        await self.package.setup(self.bot)
        self.assertEqual(len(self.cog.queues.list_queues(1)), 1)
        self.assertEqual(source.read_bytes(), before)

    async def test_setup_retains_scrim_and_ambiguous_budget_without_jobs(self):
        import sqlite3
        from contextlib import closing
        from test_inhouses_migration import initialize
        source = self.root / "ScrimsLoL" / "identities.sqlite3"
        source.parent.mkdir(parents=True)
        initialize(source)
        with closing(sqlite3.connect(source)) as db:
            db.execute("INSERT INTO match_games(id,guild_id,number,status,blue_side,created_at,mode) VALUES(2,1,1,'playing','a',100,'scrim')")
            db.execute("INSERT INTO nan_jobs(id,guild_id,game_id,actor_id,image_hash,image,status,result_revision,created_at) VALUES(2,1,2,20,'b',X'01','pending',0,100)")
            db.execute("INSERT INTO nan_primary_reservations(id,job_id,reserved_at,calls) VALUES(1,2,100,3),(2,999,100,3)")
            db.commit()
        await self.package.setup(self.bot)
        with self.cog.nan_global.transaction() as db:
            self.assertEqual(db.execute("SELECT category,amount FROM global_reservations ORDER BY category").fetchall()[0][:], ("ambiguous", 3))
            self.assertEqual(db.execute("SELECT count(*) FROM global_reservations").fetchone()[0], 2)
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM match_games").fetchone()[0], 0)

    async def test_interaction_callbacks_create_match_and_confirm_result(self):
        await self.package.setup(self.bot)
        notice = SimpleNamespace(id=800, edit=AsyncMock())
        panel = SimpleNamespace(id=901, edit=AsyncMock())
        thread = SimpleNamespace(id=900, add_user=AsyncMock(), send=AsyncMock(return_value=panel),
                                 fetch_message=AsyncMock(return_value=panel), edit=AsyncMock())
        channel = SimpleNamespace(id=10, send=AsyncMock(return_value=notice), fetch_message=AsyncMock(return_value=notice),
                                  create_thread=AsyncMock(return_value=thread))
        guild = SimpleNamespace(id=1, get_channel=lambda channel_id: channel,
                                get_thread=lambda thread_id: thread if thread_id == 900 else None,
                                get_member=lambda user_id: SimpleNamespace(id=user_id))
        qid = self.cog.queues.create_queue(1, "Queue", 10)
        self.cog._refresh_inhouse_queue = AsyncMock()
        for index, lane in enumerate(("top", "jungle", "mid", "adc", "support") * 2):
            interaction = SimpleNamespace(guild=guild, user=SimpleNamespace(id=100 + index),
                                          followup=SimpleNamespace(send=AsyncMock()))
            await self.cog.inhouse_join_interaction(interaction, qid, lane, None, False)
            interaction.followup.send.assert_awaited_once()
        reservation = self.cog.queues.pending()[0]
        for user_id in range(100, 110):
            interaction = SimpleNamespace(guild=guild, user=SimpleNamespace(id=user_id),
                                          message=notice, followup=SimpleNamespace(send=AsyncMock()))
            await self.cog.inhouse_ready_interaction(interaction, True)
            interaction.followup.send.assert_awaited_once()
        reservation = self.cog.queues.get_reservation(1, reservation["id"])
        self.assertEqual(reservation["status"], "started")
        self.assertEqual(reservation["lobby_thread_id"], 900)
        actor = next(p["user_id"] for p in reservation["players"] if p["side"] == "a")
        opponent = next(p["user_id"] for p in reservation["players"] if p["side"] == "b")
        thread.guild = guild
        proposal = SimpleNamespace(guild=guild, channel=thread, user=SimpleNamespace(id=actor), id=111,
                                   followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_result_interaction(proposal, "a")
        proposal.followup.send.assert_awaited_once()
        confirmation = SimpleNamespace(guild=guild, channel=thread, user=SimpleNamespace(id=opponent), id=112,
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_result_decision(confirmation, True)
        confirmation.followup.send.assert_awaited_once()
        self.assertEqual(self.cog.matches.get_match(1, reservation["match_id"])["winner"], "a")
        self.assertEqual(self.cog.ratings.profile(1, actor, 0, 0)["games"], 1)

    async def test_dashboard_summary_restricts_access_and_contains_no_credentials(self):
        await self.package.setup(self.bot)
        admin = SimpleNamespace(id=10, guild_permissions=SimpleNamespace(manage_guild=True))
        guild = SimpleNamespace(id=1, get_member=lambda uid: admin if uid == 10 else None)
        self.bot.get_guild = lambda guild_id: guild if guild_id == 1 else None
        self.bot.is_mod = AsyncMock(return_value=False)
        self.bot.get_shared_api_tokens = AsyncMock(side_effect=AssertionError("must not access credentials"))
        self.cog.queues.create_queue(1, "Queue", 10)
        result = await self.cog.dashboard_home(1, user=SimpleNamespace(id=10))
        self.assertEqual(result["web_content"]["open_queues"], 1)
        self.assertNotIn("Scrim", repr(result))
        self.assertNotIn("api_key", repr(result))
        denied = await self.cog.dashboard_home(1, user=SimpleNamespace(id=11))
        self.assertEqual(denied["error_code"], 403)
        self.bot.get_shared_api_tokens.assert_not_awaited()
