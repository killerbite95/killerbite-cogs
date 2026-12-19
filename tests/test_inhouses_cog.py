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
                                   guilds=[], owner_ids={99}, intents=SimpleNamespace(voice_states=True))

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

    async def test_queue_deletion_cleans_waiting_state_and_preserves_audit(self):
        import sqlite3
        from contextlib import closing
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.join(1, q, 102, 'mid')
        invite = self.cog.queues.invite(1, q, 101, 102)
        self.cog.queues.delete_queue(1, q, 99)
        self.assertEqual(self.cog.queues.list_queues(1), [])
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT deleted,enabled FROM inhouse_queues WHERE id=?', (q,)).fetchone(), (1, 0))
            self.assertEqual(db.execute('SELECT count(*) FROM inhouse_entries').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT status FROM inhouse_duo_invites WHERE id=?', (invite,)).fetchone()[0], 'expired')
            self.assertEqual(db.execute("SELECT count(*) FROM moderation_actions WHERE action='queue_delete'").fetchone()[0], 1)
        with self.assertRaises(Exception):
            self.cog.queues.join(1, q, 103, 'top')
        self.cog.queues.initialize()
        self.assertEqual(self.cog.queues.list_queues(1), [])

    async def test_deletion_refuses_active_match_and_preserves_result_afterwards(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, reservation)['players']
        for player in players:
            result = self.cog.queues.ready(1, reservation, player['user_id'], True, now=51)
        game = result['match_id']
        with self.assertRaisesRegex(Exception, 'active matches'):
            self.cog.queues.delete_queue(1, q, 99)
        a = next(p['user_id'] for p in players if p['side'] == 'a')
        b = next(p['user_id'] for p in players if p['side'] == 'b')
        event = self.cog.matches.report(1, game, a, 'a', now=60)
        self.cog.matches.respond(1, game, b, event, True, now=61)
        before = self.cog.ratings.profile(1, a, 0, 0)
        self.cog.queues.delete_queue(1, q, 99)
        self.assertEqual(self.cog.matches.get_match(1, game)['winner'], 'a')
        self.assertEqual(self.cog.ratings.profile(1, a, 0, 0), before)

    async def test_closed_queue_buttons_and_backend(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueView
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.join(1, q, 102, 'mid')
        self.cog.queues.configure(1, q, False)
        view = QueueView(self.cog, enabled=False)
        self.assertTrue(view.join.disabled and view.duo.disabled)
        self.assertFalse(view.leave.disabled or view.disband.disabled)
        with self.assertRaisesRegex(Exception, 'closed'):
            self.cog.queues.invite(1, q, 101, 102)
        self.cog.queues.leave(1, q, 101)
        self.cog.queues.configure(1, q, True)
        view = QueueView(self.cog, enabled=True)
        self.assertFalse(view.join.disabled or view.duo.disabled)

    async def test_quick_role_change_preserves_secondary_and_fill(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top', 'mid', True)
        self.cog.queues.join(1, q, 101, 'jungle', None, False, None, True)
        entry = self.cog.queues.get_queue(1, q)['entries'][0]
        self.assertEqual((entry['primary_lane'], entry['secondary_lane'], entry['fill']), ('jungle', 'mid', 1))
        self.cog.queues.join(1, q, 101, 'mid', None, False, None, True)
        entry = self.cog.queues.get_queue(1, q)['entries'][0]
        self.assertEqual((entry['primary_lane'], entry['secondary_lane'], entry['fill']), ('mid', 'jungle', 1))

    async def test_quick_role_buttons_follow_queue_state(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueView
        for enabled in (False, True):
            view = QueueView(self.cog, enabled)
            for lane in ('top', 'jungle', 'mid', 'adc', 'support'):
                self.assertEqual(getattr(view, lane).disabled, not enabled)
            self.assertEqual(view.join.label, 'Join queue' if enabled else 'Queue closed')
            self.assertFalse(view.leave.disabled)
        self.assertEqual(QueueView(self.cog, False, scheduled=True).join.label, 'Outside scheduled hours')
        self.assertEqual(QueueView(self.cog, False, suspended=True).join.label, 'Queue suspended')

    async def test_queue_panel_shows_progress_and_human_rating_scope(self):
        await self.package.setup(self.bot)
        import discord
        class CaptureEmbed(FakeEmbed):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.__dict__.update(kwargs)
        q = self.cog.queues.create_queue(1, 'Principal', 10)
        self.cog.queues.join(1, q, 101, 'top', 'mid', True)
        with patch.object(discord, 'Embed', CaptureEmbed):
            _, embed = await self.cog._inhouse_queue_embed(1, q)
            self.assertIn('ABIERTA', embed.description)
            self.assertIn('Jugadores: 1/10', embed.description)
            self.assertIn('Faltan 9 plazas', embed.description)
            self.assertIn('MMR global', embed.fields[-1]['value'])
            self.assertIn('acepta cualquier posición', embed.fields[1]['value'])
            self.cog.ratings.set_queue_scope(1, q, True, 99)
            _, embed = await self.cog._inhouse_queue_embed(1, q)
            self.assertIn('MMR independiente', embed.fields[-1]['value'])
            queue = self.cog.queues.get_queue(1, q)
            with patch.object(self.cog.queues, 'get_queue', return_value={**queue, 'schedule_open': False}):
                _, embed = await self.cog._inhouse_queue_embed(1, q)
                self.assertIn('PROGRAMADA', embed.description)
            self.cog.queues.configure(1, q, False)
            _, embed = await self.cog._inhouse_queue_embed(1, q)
            self.assertIn('CERRADA', embed.description)
            self.cog.queues.configure(1, q, True)
            self.cog.queues.set_suspended(1, q, True, 99)
            _, embed = await self.cog._inhouse_queue_embed(1, q)
            self.assertIn('SUSPENDIDA', embed.description)

    async def test_queue_suspension_blocks_new_actions_and_preserves_waiters(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top', 'jungle', 'mid', 'adc', 'support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        invite = self.cog.queues.invite(1, q, 100, 101, now=21)
        self.cog.queues.set_suspended(1, q, True, 99)
        self.cog.queues.initialize()
        self.assertTrue(self.cog.queues.get_queue(1, q)['suspended'])
        self.assertEqual(len(self.cog.queues.get_queue(1, q)['entries']), 10)
        self.assertEqual(self.cog.queues.queues_ready_to_match(), [])
        with self.assertRaisesRegex(Exception, 'Queue is suspended'):
            self.cog.queues.join(1, q, 999, 'top', now=30)
        with self.assertRaisesRegex(Exception, 'Queue is suspended'):
            self.cog.queues.reserve(1, q, now=30)
        with self.assertRaisesRegex(Exception, 'Queue is suspended'):
            self.cog.queues.respond_invite(1, invite, 101, True)
        self.cog.queues.leave(1, q, 109)
        self.cog.queues.set_suspended(1, q, False, 99)
        self.cog.queues.join(1, q, 109, 'support', now=31)
        self.assertTrue(self.cog.queues.reserve(1, q, now=32))

    async def test_queue_suspension_allows_existing_ready_check_to_finish(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top', 'jungle', 'mid', 'adc', 'support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=30)
        self.cog.queues.set_suspended(1, q, True, 99)
        for player in self.cog.queues.get_reservation(1, reservation)['players']:
            result = self.cog.queues.ready(1, reservation, player['user_id'], True, now=40)
        self.assertEqual(result['status'], 'started')

    async def test_preferences_preserve_current_roles_and_explain_restrictions(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        self.cog.queues.join(1, q, 101, 'top', 'mid', True)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), message=SimpleNamespace(id=123), user=SimpleNamespace(id=101),
                                      response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_preferences(interaction)
        view = interaction.followup.send.await_args.kwargs['view']
        self.assertEqual((view.primary, view.secondary, view.allow_fill), ('top', 'mid', True))
        self.assertEqual(view.submit.label, 'Save positions')
        self.cog.queues.configure(1, q, False)
        await self.cog.inhouse_preferences(interaction)
        self.assertNotIn('view', interaction.followup.send.await_args.kwargs)

    async def test_personal_queue_status_survives_ready_and_lobby(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), message=SimpleNamespace(id=123), user=SimpleNamespace(id=100),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_my_status(interaction)
        self.assertIn('No estás', interaction.followup.send.await_args.kwargs['content'])
        for i, lane in enumerate(('top', 'jungle', 'mid', 'adc', 'support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        await self.cog.inhouse_my_status(interaction)
        self.assertIn('Estás en esta cola', interaction.followup.send.await_args.kwargs['content'])
        reservation = self.cog.queues.reserve(1, q, now=30)
        self.cog.queues.set_notice(1, reservation, 10, 555)
        await self.cog.inhouse_my_status(interaction)
        self.assertIn('/1/10/555', interaction.followup.send.await_args.kwargs['content'])
        for player in self.cog.queues.get_reservation(1, reservation)['players']:
            self.cog.queues.ready(1, reservation, player['user_id'], True, now=40)
        self.cog.queues.set_lobby(1, reservation, 777)
        await self.cog.inhouse_my_status(interaction)
        self.assertIn('<#777>', interaction.followup.send.await_args.kwargs['content'])
        interaction.guild.id = 2
        await self.cog.inhouse_my_status(interaction)
        self.assertIn('Queue not found', interaction.followup.send.await_args.kwargs['content'])

    async def test_quick_role_button_joins_and_rejects_closed_queue(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        self.cog._inhouse_try_reserve = AsyncMock()
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), message=SimpleNamespace(id=123),
                                      user=SimpleNamespace(id=101), followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_quick_join(interaction, 'top')
        self.assertEqual(self.cog.queues.get_queue(1, q)['entries'][0]['primary_lane'], 'top')
        self.cog.queues.configure(1, q, False)
        await self.cog.inhouse_quick_join(interaction, 'mid')
        self.assertEqual(self.cog.queues.get_queue(1, q)['entries'][0]['primary_lane'], 'top')

    async def test_join_reports_saved_preferences_even_if_discord_refresh_fails(self):
        await self.package.setup(self.bot)
        import discord
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog._refresh_inhouse_queue = AsyncMock(side_effect=discord.HTTPException())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=101),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_join_interaction(interaction, q, 'top', 'mid', False)
        text = interaction.followup.send.await_args.kwargs['content']
        self.assertIn('TOP / MID', text)
        self.assertIn('No se pudo actualizar', text)
        self.assertEqual(self.cog.queues.get_queue(1, q)['entries'][0]['secondary_lane'], 'mid')

    async def test_manage_panel_opens_and_closes_queue(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        self.cog._inhouse_try_reserve = AsyncMock()
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_manage_action(interaction, q, 'queue', False)
        self.assertFalse(self.cog.queues.get_queue(1, q)['enabled'])
        await self.cog.inhouse_manage_action(interaction, q, 'queue', True)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])

    async def test_manage_command_home_and_specific_queue(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouses import QueueAdminHomeView
        for i in range(7):
            self.cog.queues.create_queue(1, f'Queue {i}', 10+i)
        self.cog._reply = AsyncMock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)))
        await self.cog.inhouse_manage(ctx)
        home = self.cog._reply.await_args.kwargs['view']
        self.assertIsInstance(home, QueueAdminHomeView)
        self.assertEqual(len(home.children[0].options), 5)
        self.assertFalse(home.next.disabled)
        _, second = await self.cog._inhouse_admin_home_page(1, 99, 1)
        self.assertEqual(len(second.children[0].options), 2)
        await self.cog.inhouse_manage(ctx, 1)
        self.assertEqual(self.cog._reply.await_args.kwargs['view'].queue_id, 1)
        await self.cog.inhouse_manage(ctx, 999)
        self.assertIn('No existe una cola activa', self.cog._reply.await_args.args[1])
        self.cog.queues.delete_queue(1, 1, 99)
        await self.cog.inhouse_manage(ctx, 1)
        self.assertIn('No existe una cola activa', self.cog._reply.await_args.args[1])

    async def test_admin_home_select_and_permission_recheck(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouses import QueueAdminSelect
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        _, view = await self.cog._inhouse_admin_home_page(1, 99)
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        self.assertTrue(await view.interaction_check(interaction))
        select = view.children[0]
        select.view, select.values = view, [str(q)]
        await QueueAdminSelect.callback(select, interaction)
        self.assertEqual(interaction.followup.send.await_args.kwargs['view'].queue_id, q)
        interaction.user.guild_permissions.manage_guild = False
        self.assertFalse(await view.interaction_check(interaction))
        self.cog.queues.delete_queue(1, q, 99)
        await QueueAdminSelect.callback(select, interaction)
        self.assertIn('eliminada', interaction.followup.send.await_args.kwargs['content'])

    async def test_queue_action_confirmation_and_stale_state(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueActionConfirmView
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        confirm = QueueActionConfirmView(self.cog, 1, q, 99, 'queue', False, True)
        self.assertTrue(await confirm.interaction_check(interaction))
        await QueueActionConfirmView.confirm(confirm, interaction, None)
        self.assertFalse(self.cog.queues.get_queue(1, q)['enabled'])
        await QueueActionConfirmView.confirm(confirm, interaction, None)
        self.assertIn('ya se ha utilizado', interaction.response.send_message.await_args.args[0])
        stale = QueueActionConfirmView(self.cog, 1, q, 99, 'queue', False, True)
        await QueueActionConfirmView.confirm(stale, interaction, None)
        self.assertIn('configuración cambió', interaction.followup.send.await_args.kwargs['content'])
        self.cog.queues.delete_queue(1, q, 99)
        deleted = QueueActionConfirmView(self.cog, 1, q, 99, 'queue', True, False)
        await QueueActionConfirmView.confirm(deleted, interaction, None)
        self.assertIn('eliminada', interaction.followup.send.await_args.kwargs['content'])
        interaction.user.guild_permissions.manage_guild = False
        self.assertFalse(await deleted.interaction_check(interaction))

    async def test_confirmation_time_custom_and_quick_require_final_confirmation(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import ReadyTimeView, ReadyTimeoutModal
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        self.cog.inhouse_confirm_queue_action = AsyncMock()
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        quick = ReadyTimeView(self.cog, 1, 5, 99, 120)
        for seconds in (60, 90, 120, 180):
            await quick.choose(interaction, seconds)
            self.assertEqual(interaction.response.send_message.await_args.kwargs['view'].desired, seconds)
        self.cog.inhouse_confirm_queue_action.assert_not_awaited()
        modal = ReadyTimeoutModal(self.cog, 1, 5, 99, 120)
        modal.seconds.value = '1801'
        await modal.on_submit(interaction)
        self.assertIn('entre 30 y 1800', interaction.response.send_message.await_args.args[0])
        modal.seconds.value = '150'
        await modal.on_submit(interaction)
        self.assertEqual(interaction.response.send_message.await_args.kwargs['view'].desired, 150)

    async def test_setup_preview_saves_selected_features_before_publishing(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import SetupConfirmView
        preview = SetupConfirmView(self.cog, 1, 10, 99, 'Queue', 90, False)
        interaction = SimpleNamespace(guild_id=1, guild=SimpleNamespace(id=1),
                                      user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock(), defer=AsyncMock()))
        self.assertTrue(await preview.interaction_check(interaction))
        await SetupConfirmView.toggle_duo(preview, interaction, None)
        await SetupConfirmView.toggle_fill(preview, interaction, None)
        self.assertIn('Dúos: Desactivado', preview.summary())
        self.assertIn('Fill: Desactivado', preview.summary())
        message = SimpleNamespace(id=123)
        channel = SimpleNamespace(id=10, send=AsyncMock(return_value=message))
        q = await self.cog._inhouse_create_queue(interaction.guild, channel, 'Queue', 90, False, 99, preview.allow_duo, preview.allow_fill, preview.allow_secondary)
        queue = self.cog.queues.get_queue(1, q)
        self.assertEqual((queue['ready_seconds'], queue['allow_duo'], queue['allow_fill'], queue['allow_secondary']), (90, 0, 0, 1))
        self.assertTrue(channel.send.await_args.kwargs['view'].duo.disabled)

    async def test_semantic_queue_commands_and_persistence(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        self.cog._inhouse_try_reserve = AsyncMock()
        self.cog._reply = AsyncMock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)))
        await self.cog.inhouse_close(ctx, q)
        self.assertIn('cerrado', self.cog._reply.await_args.args[1])
        self.cog.queues.initialize()
        self.assertFalse(self.cog.queues.get_queue(1, q)['enabled'])
        await self.cog.inhouse_open(ctx, q)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])
        await self.cog.inhouse_configure(ctx, q)
        self.assertEqual(self.cog._reply.await_args.kwargs['view'].queue_id, q)
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        ctx.author.guild_permissions.manage_guild = False
        await self.cog.inhouse_close(ctx, q)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])

    async def test_queue_panel_state_button_requests_confirmation(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueManageView, QueueActionConfirmView
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        _, view = await self.cog._inhouse_build_manage_panel(1, q, 99)
        self.assertEqual(view.toggle_queue.label, 'Cerrar cola')
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
        await QueueManageView.toggle_queue(view, interaction, None)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])
        self.assertIn('confirmaciones pendientes', interaction.response.send_message.await_args.args[0])
        confirmation = interaction.response.send_message.await_args.kwargs['view']
        await QueueActionConfirmView.cancel(confirmation, interaction, None)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])
        self.cog.queues.configure(1, q, False)
        _, view = await self.cog._inhouse_build_manage_panel(1, q, 99)
        self.assertEqual(view.toggle_queue.label, 'Abrir cola')
        await QueueManageView.toggle_queue(view, interaction, None)
        self.assertIn('120 segundos', interaction.response.send_message.await_args.args[0])

    async def test_confirmed_time_persists_and_old_confirmation_is_rejected(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_confirm_queue_action(interaction, q, 'timeout', 180, 120)
        self.cog.queues.initialize()
        self.assertEqual(self.cog.queues.get_queue(1, q)['ready_seconds'], 180)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])
        await self.cog.inhouse_confirm_queue_action(interaction, q, 'timeout', 90, 120)
        self.assertEqual(self.cog.queues.get_queue(1, q)['ready_seconds'], 180)
        self.assertIn('configuración cambió', interaction.followup.send.await_args.kwargs['content'])

    async def test_old_confirmation_rejected_even_if_state_was_changed_back(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueManageView, QueueActionConfirmView
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        _, view = await self.cog._inhouse_build_manage_panel(1, q, 99)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        await QueueManageView.toggle_queue(view, interaction, None)
        confirmation = interaction.response.send_message.await_args.kwargs['view']
        self.cog.queues.configure(1, q, False)
        self.cog.queues.configure(1, q, True)
        await QueueActionConfirmView.confirm(confirmation, interaction, None)
        self.assertTrue(self.cog.queues.get_queue(1, q)['enabled'])
        self.assertIn('configuración cambió', interaction.followup.send.await_args.kwargs['content'])

    async def test_all_queue_settings_reject_stale_revisions_atomically(self):
        await self.package.setup(self.bot)
        setters = (
            lambda q, r: self.cog.queues.set_suspended(1, q, True, 99, r),
            lambda q, r: self.cog.queues.set_test_mode(1, q, True, 99, r),
            lambda q, r: self.cog.queues.set_queue_feature(1, q, 'duo', False, 99, r),
            lambda q, r: self.cog.queues.set_mmr_limits(1, q, 900, 1100, 99, r),
            lambda q, r: self.cog.queues.set_schedule(1, q, 1, 600, 720, 'UTC', 99, r),
            lambda q, r: self.cog.queues.set_required_role(1, q, 'mid', 123, 99, r),
            lambda q, r: self.cog.queues.set_lobby_info(1, q, 'Original', 99, r),
            lambda q, r: self.cog.ratings.set_queue_scope(1, q, True, 99, r),
        )
        for index, setter in enumerate(setters):
            q = self.cog.queues.create_queue(1, f'Queue {index}', 10)
            revision = self.cog.queues.get_queue(1, q)['config_revision']
            self.cog.queues.set_lobby_info(1, q, 'Nuevo', 99)
            with self.assertRaisesRegex(Exception, 'Queue settings changed'):
                setter(q, revision)
            self.assertEqual(self.cog.queues.get_queue(1, q)['lobby_info'], 'Nuevo')
            current = self.cog.queues.get_queue(1, q)['config_revision']
            setter(q, current)
            self.assertGreater(self.cog.queues.get_queue(1, q)['config_revision'], current)

    async def test_manage_action_rechecks_revoked_permissions(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=False)),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_manage_action(interaction, q, 'duo', False, 0)
        self.assertTrue(self.cog.queues.get_queue(1, q)['allow_duo'])
        self.assertIn('permisos', interaction.followup.send.await_args.kwargs['content'])

    async def test_concurrent_settings_from_same_panel_allow_only_one_write(self):
        import threading
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        revision = self.cog.queues.get_queue(1, q)['config_revision']
        barrier = threading.Barrier(2)
        def update(kind):
            barrier.wait(timeout=5)
            try:
                if kind == 'lobby':
                    self.cog.queues.set_lobby_info(1, q, 'Instrucciones', 99, revision)
                else:
                    self.cog.queues.set_mmr_limits(1, q, 900, 1100, 100, revision)
                return 'saved'
            except Exception as exc:
                return str(exc)
        results = await asyncio.gather(asyncio.to_thread(update, 'lobby'), asyncio.to_thread(update, 'mmr'))
        self.assertEqual(results.count('saved'), 1)
        self.assertEqual(sum('Queue settings changed' in result for result in results), 1)
        self.assertEqual(self.cog.queues.get_queue(1, q)['config_revision'], revision + 1)

    async def test_manage_panel_displays_live_configuration_privately(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog._inhouse_send_manage_panel(interaction, q)
        args = interaction.followup.send.await_args.kwargs
        self.assertTrue(args['ephemeral'])
        self.assertEqual(len(args['embed'].fields), 5)
        self.assertEqual(args['view'].queue_id, q)
        self.assertEqual(args['view'].user_id, 99)

    async def test_manage_panel_updates_test_mode_and_ready_timeout(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_manage_action(interaction, q, 'test', True)
        await self.cog.inhouse_manage_action(interaction, q, 'timeout', 90)
        queue = self.cog.queues.get_queue(1, q)
        self.assertEqual((queue['test_mode'], queue['ready_seconds']), (1, 90))

    async def test_test_mode_does_not_change_during_ready_check(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=50)
        with self.assertRaisesRegex(Exception, 'ready check'):
            self.cog.queues.set_test_mode(1, q, True, 99)
        self.assertFalse(self.cog.queues.get_queue(1, q)['test_mode'])
        self.assertEqual(self.cog.queues.get_reservation(1, reservation)['status'], 'ready')
        for feature in ('duo', 'fill', 'secondary'):
            with self.assertRaisesRegex(Exception, 'ready check'):
                self.cog.queues.set_queue_feature(1, q, feature, False, 99)

    async def test_test_mode_games_remain_excluded_from_ratings(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_test_mode(1, q, True, 99)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, reservation)['players']
        for player in players:
            result = self.cog.queues.ready(1, reservation, player['user_id'], True, now=51)
        game = result['match_id']
        a = next(p['user_id'] for p in players if p['side'] == 'a')
        b = next(p['user_id'] for p in players if p['side'] == 'b')
        report = self.cog.matches.report(1, game, a, 'a', now=60)
        self.cog.matches.respond(1, game, b, report, True, now=61)
        self.assertTrue(self.cog.matches.get_match(1, game)['is_test'])
        self.assertIsNone(self.cog.ratings.profile(1, a, 0, 0))

    async def test_voice_is_disabled_by_default_and_excludes_test_games(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.voice.configure(1, True, 20, 30, 99)
        self.cog.queues.set_test_mode(1, q, True, 99)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        for player in self.cog.queues.get_reservation(1, rid)['players']:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        self.assertIsNone(self.cog.voice.session(1, result['match_id']))
        self.assertIsNone(self.cog.voice.config(2))

    async def test_voice_rooms_are_private_idempotent_and_cleaned_after_result(self):
        await self.package.setup(self.bot)
        import discord
        class Category: pass
        class Member:
            def __init__(self, user_id, waiting):
                self.id = user_id
                self.voice = SimpleNamespace(channel=waiting)
                self.move_to = AsyncMock()
        discord.CategoryChannel = Category
        discord.PermissionOverwrite = lambda **kwargs: SimpleNamespace(**kwargs)
        guild = SimpleNamespace(id=1, default_role=object(), me=object())
        category = Category()
        category.guild, category.id = guild, 20
        waiting = SimpleNamespace(id=30)
        members = {100+i: Member(100+i, waiting) for i in range(10)}
        channels = {20: category, 30: waiting}
        guild.get_member = lambda user_id: members.get(user_id)
        guild.get_channel = lambda channel_id: channels.get(channel_id)
        created = []
        async def create(name, **kwargs):
            room = SimpleNamespace(id=200+len(created), name=name, guild=guild, category_id=20,
                                   members=[], overwrites=kwargs['overwrites'], delete=AsyncMock(), set_permissions=AsyncMock())
            channels[room.id] = room
            created.append(room)
            return room
        guild.create_voice_channel = AsyncMock(side_effect=create)
        self.cog.voice.configure(1, True, 20, 30, 99)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, rid)['players']
        for player in players:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        game = result['match_id']
        await self.cog._voice_reconcile(guild, game)
        self.assertEqual(len(created), 2)
        for room in created:
            self.assertFalse(room.overwrites[guild.default_role].view_channel)
            self.assertEqual(len(room.overwrites), 7)
        self.assertEqual(sum(member.move_to.await_count for member in members.values()), 10)
        await self.cog._voice_reconcile(guild, game)
        self.assertEqual(len(created), 2)
        self.assertEqual(sum(member.move_to.await_count for member in members.values()), 10)
        self.bot.get_guild = lambda guild_id: guild if guild_id == 1 else None
        affected = next(room for room in created if members[100] in room.overwrites)
        affected.set_permissions.side_effect = discord.HTTPException()
        with self.assertRaisesRegex(Exception, 'revoke voice access'):
            await self.cog.red_delete_data_for_user(requester='discord_deleted_user', user_id=100)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM match_lineups WHERE user_id=100').fetchone()[0], 1)
        affected.set_permissions.side_effect = None
        a = next(p['user_id'] for p in players if p['side'] == 'a')
        b = next(p['user_id'] for p in players if p['side'] == 'b')
        report = self.cog.matches.report(1, game, a, 'a', now=60)
        self.cog.matches.respond(1, game, b, report, True, now=61)
        await self.cog._voice_reconcile(guild, game)
        self.assertTrue(all(room.delete.await_count == 1 for room in created))
        self.assertTrue(all(room['state'] == 'deleted' for room in self.cog.voice.session(1, game)['rooms']))

    async def test_voice_snapshot_error_does_not_prevent_match_creation(self):
        import sqlite3
        await self.package.setup(self.bot)
        def fail(*args):
            raise sqlite3.OperationalError('synthetic voice failure')
        self.cog.queues.voice = SimpleNamespace(prepare_in_transaction=fail)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        for player in self.cog.queues.get_reservation(1, rid)['players']:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        self.assertEqual(self.cog.matches.get_match(1, result['match_id'])['status'], 'playing')

    async def test_voice_verified_bind_and_late_completion_are_idempotent(self):
        await self.package.setup(self.bot)
        self.cog.voice.configure(1, True, 20, None, 99)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        for player in self.cog.queues.get_reservation(1, rid)['players']:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        game = result['match_id']
        name = self.cog.voice.claim(1, game, 'a')
        self.cog.voice.uncertain(1, game, 'a', name)
        self.cog.voice.bind_verified(1, game, 'a', name, 200, 99)
        self.cog.voice.complete(1, game, 'a', name, 200)
        self.assertEqual(self.cog.voice.session(1, game)['rooms'][0]['channel_id'], 200)

    async def test_voice_bind_rejects_public_room_and_accepts_verified_team(self):
        await self.package.setup(self.bot)
        class Principal:
            def __init__(self, value): self.id = value
        guild = SimpleNamespace(id=1, default_role=Principal(1), me=Principal(2))
        members = {100+i: Principal(100+i) for i in range(10)}
        guild.get_member = lambda member_id: members.get(member_id)
        self.cog.voice.configure(1, True, 20, None, 99)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, rid)['players']
        for player in players:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        game = result['match_id']
        name = self.cog.voice.claim(1, game, 'a')
        self.cog.voice.uncertain(1, game, 'a', name)
        team = [members[p['user_id']] for p in players if p['side'] == 'a']
        denied = SimpleNamespace(view_channel=False, connect=False)
        allowed = SimpleNamespace(view_channel=True, connect=True)
        overwrites = {guild.default_role: allowed, guild.me: allowed, **{member: allowed for member in team}}
        channel = SimpleNamespace(id=200, name=name, guild=guild, category_id=20, overwrites=overwrites,
                                  overwrites_for=lambda member: overwrites[member])
        ctx = SimpleNamespace(guild=guild, author=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)))
        self.cog._reply = AsyncMock()
        self.cog._schedule_voice = unittest.mock.Mock()
        await self.cog.inhouse_voice_bind(ctx, game, 'a', channel)
        self.assertEqual(self.cog.voice.session(1, game)['rooms'][0]['state'], 'uncertain')
        overwrites[guild.default_role] = denied
        await self.cog.inhouse_voice_bind(ctx, game, 'a', channel)
        self.assertEqual(self.cog.voice.session(1, game)['rooms'][0]['state'], 'active')

    async def test_uncertain_voice_creation_is_not_retried_or_treated_as_revoked(self):
        await self.package.setup(self.bot)
        import discord
        class Category: pass
        class Member:
            def __init__(self, user_id):
                self.id = user_id
        discord.CategoryChannel = Category
        discord.PermissionOverwrite = lambda **kwargs: SimpleNamespace(**kwargs)
        guild = SimpleNamespace(id=1, default_role=object(), me=object())
        category = Category()
        category.guild, category.id = guild, 20
        members = {100+i: Member(100+i) for i in range(10)}
        guild.get_member = lambda user_id: members.get(user_id)
        guild.get_channel = lambda channel_id: category if channel_id == 20 else None
        guild.create_voice_channel = AsyncMock(side_effect=discord.HTTPException())
        self.cog.voice.configure(1, True, 20, None, 99)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        for player in self.cog.queues.get_reservation(1, rid)['players']:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        game = result['match_id']
        await self.cog._voice_reconcile(guild, game)
        await self.cog._voice_reconcile(guild, game)
        self.assertEqual(guild.create_voice_channel.await_count, 2)
        self.assertTrue(all(room['state'] == 'uncertain' for room in self.cog.voice.session(1, game)['rooms']))
        with self.assertRaisesRegex(Exception, 'uncertain voice room'):
            await self.cog.red_delete_data_for_user(requester='discord_deleted_user', user_id=100)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM match_lineups WHERE user_id=100').fetchone()[0], 1)

    async def test_season_tracks_only_new_competitive_games_and_corrections(self):
        import sqlite3
        from contextlib import closing
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        def play(now, winner):
            for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
                self.cog.queues.join(1, q, 100+i, lane, now=now)
            rid = self.cog.queues.reserve(1, q, now=now)
            players = self.cog.queues.get_reservation(1, rid)['players']
            for player in players:
                result = self.cog.queues.ready(1, rid, player['user_id'], True, now=now+1)
            game = result['match_id']
            a = next(p['user_id'] for p in players if p['side'] == 'a')
            b = next(p['user_id'] for p in players if p['side'] == 'b')
            report = self.cog.matches.report(1, game, a, winner, now=now+2)
            self.cog.matches.respond(1, game, b, report, True, now=now+3)
            return game
        prior = play(10, 'a')
        season = self.cog.seasons.start(1, 'Primera', 99, now=20)
        current = play(30, 'a')
        self.assertEqual(len(self.cog.seasons.leaderboard(1, season)), 10)
        self.assertEqual(sum(row['wins'] for row in self.cog.seasons.leaderboard(1, season)), 5)
        self.cog.seasons.close(1, 99, now=40, expected_id=season)
        subsequent = play(50, 'b')
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT game_id FROM inhouse_season_games').fetchall(), [(current,)])
            before = db.execute('SELECT side,lane,user_id FROM match_lineups WHERE game_id=? ORDER BY side,lane', (subsequent,)).fetchall()
        self.cog.matches.staff_result(1, current, 99, 'b', 'correction', now=60)
        rows = self.cog.seasons.leaderboard(1, season)
        self.assertEqual(len(rows), 10)
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT side,lane,user_id FROM match_lineups WHERE game_id=? ORDER BY side,lane', (subsequent,)).fetchall(), before)
            self.assertEqual(db.execute('SELECT winner FROM match_games WHERE id=?', (subsequent,)).fetchone()[0], 'b')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM inhouse_season_games WHERE game_id IN (?,?)', (prior, subsequent)).fetchone()[0], 0)
        self.assertEqual(self.cog.seasons.get(1, season)['status'], 'closed')
        with self.assertRaises(Exception):
            self.cog.seasons.get(2, season)
        self.cog.matches.staff_void(1, current, 99, 'void', now=70)
        self.assertEqual(self.cog.seasons.leaderboard(1, season), [])

    async def test_season_does_not_assign_test_games_or_stale_close(self):
        import sqlite3
        from contextlib import closing
        await self.package.setup(self.bot)
        season = self.cog.seasons.start(1, 'Primera', 99, now=10)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_test_mode(1, q, True, 99)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=20)
        rid = self.cog.queues.reserve(1, q, now=20)
        for player in self.cog.queues.get_reservation(1, rid)['players']:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=21)
        self.assertTrue(self.cog.matches.get_match(1, result['match_id'])['is_test'])
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM inhouse_season_games').fetchone()[0], 0)
        self.cog.seasons.close(1, 99, now=30, expected_id=season)
        later = self.cog.seasons.start(1, 'Segunda', 99, now=40)
        with self.assertRaisesRegex(Exception, 'outdated'):
            self.cog.seasons.close(1, 99, now=50, expected_id=season)
        self.assertEqual(self.cog.seasons.get(1, later)['status'], 'active')

    async def test_season_closed_while_game_playing_keeps_its_result_after_restart(self):
        await self.package.setup(self.bot)
        season = self.cog.seasons.start(1, 'Primera', 99, now=10)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=20)
        rid = self.cog.queues.reserve(1, q, now=20)
        players = self.cog.queues.get_reservation(1, rid)['players']
        for player in players:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=21)
        self.cog.seasons.close(1, 99, now=22, expected_id=season)
        a = next(p['user_id'] for p in players if p['side'] == 'a')
        b = next(p['user_id'] for p in players if p['side'] == 'b')
        report = self.cog.matches.report(1, result['match_id'], a, 'a', now=23)
        self.cog.matches.respond(1, result['match_id'], b, report, True, now=24)
        tasks = [self.cog._recovery_task, self.cog._icon_task]
        self.cog.cog_unload()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.package.setup(self.bot)
        self.assertEqual(self.cog.seasons.get(1, season)['status'], 'closed')
        self.assertEqual(len(self.cog.seasons.leaderboard(1, season)), 10)

    async def test_queue_features_enforce_policy_and_survive_restart(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for feature in ('duo', 'fill', 'secondary'):
            self.cog.queues.set_queue_feature(1, q, feature, False, 99)
        with self.assertRaisesRegex(Exception, 'Fill is disabled'):
            self.cog.queues.join(1, q, 101, None, None, True)
        with self.assertRaisesRegex(Exception, 'Secondary position'):
            self.cog.queues.join(1, q, 101, 'top', 'mid')
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.join(1, q, 102, 'mid')
        with self.assertRaisesRegex(Exception, 'Duos are disabled'):
            self.cog.queues.invite(1, q, 101, 102)
        self.cog.queues.initialize()
        queue = self.cog.queues.get_queue(1, q)
        self.assertEqual((queue['allow_duo'], queue['allow_fill'], queue['allow_secondary']), (0, 0, 0))
        self.cog.queues.set_queue_feature(1, q, 'duo', True, 99)
        self.assertTrue(self.cog.queues.invite(1, q, 101, 102))

    async def test_mmr_limits_enforce_new_entries_without_removing_waiters(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        other = self.cog.queues.create_queue(2, 'Other', 20)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.set_mmr_limits(1, q, 1001, None, 99)
        self.assertEqual(self.cog.queues.get_queue(1, q)['entries'][0]['user_id'], 101)
        with self.assertRaisesRegex(Exception, 'MMR does not meet'):
            self.cog.queues.join(1, q, 102, 'mid')
        self.cog.queues.join(2, other, 102, 'mid')
        self.cog.queues.set_mmr_limits(1, q, None, 999, 99)
        with self.assertRaisesRegex(Exception, 'MMR does not meet'):
            self.cog.queues.join(1, q, 103, 'mid')
        self.cog.queues.set_mmr_limits(1, q, 900, 1100, 99)
        self.cog.queues.join(1, q, 103, 'mid')
        self.cog.queues.initialize()
        self.assertEqual((self.cog.queues.get_queue(1, q)['min_mmr'], self.cog.queues.get_queue(1, q)['max_mmr']), (900, 1100))
        with self.assertRaisesRegex(Exception, 'Minimum MMR'):
            self.cog.queues.set_mmr_limits(1, q, 1200, 1100, 99)
        self.assertEqual(self.cog.queues.get_queue(1, q)['min_mmr'], 900)

    async def test_queue_role_restrictions_enforce_positions_and_fill(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        other = self.cog.queues.create_queue(2, 'Other', 20)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.set_required_role(1, q, 'queue', 200, 99)
        self.cog.queues.set_required_role(1, q, 'mid', 201, 99)
        self.assertEqual(self.cog.queues.get_queue(1, q)['entries'][0]['user_id'], 101)
        with self.assertRaisesRegex(Exception, 'roles are unavailable'):
            self.cog.queues.join(1, q, 102, 'top')
        with self.assertRaisesRegex(Exception, 'required'):
            self.cog.queues.join(1, q, 102, 'mid', member_role_ids=(200,))
        with self.assertRaisesRegex(Exception, 'required'):
            self.cog.queues.join(1, q, 102, 'top', 'mid', member_role_ids=(200,))
        with self.assertRaisesRegex(Exception, 'required'):
            self.cog.queues.join(1, q, 102, None, None, True, member_role_ids=(200,))
        self.cog.queues.join(1, q, 102, 'mid', member_role_ids=(200, 201))
        self.cog.queues.join(2, other, 103, 'mid')
        self.cog.queues.initialize()
        self.assertEqual(self.cog.queues.get_queue(1, q)['role_rules'], {'queue': 200, 'mid': 201})
        self.cog.queues.set_required_role(1, q, 'mid', None, 99)
        self.cog.queues.join(1, q, 104, None, None, True, member_role_ids=(200,))
        with self.assertRaisesRegex(Exception, 'Queue not found'):
            self.cog.queues.set_required_role(2, q, 'queue', 200, 99)

    async def test_lobby_instructions_are_snapshotted_and_guild_isolated(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_lobby_info(1, q, 'Crear la partida privada @everyone', 99)
        for i, lane in enumerate(('top', 'jungle', 'mid', 'adc', 'support') * 2):
            self.cog.queues.join(1, q, 100 + i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=30)
        self.cog.queues.set_lobby_info(1, q, 'Instrucciones nuevas', 99)
        self.cog.queues.initialize()
        self.assertEqual(self.cog.queues.get_reservation(1, reservation)['lobby_info'], 'Crear la partida privada @everyone')
        self.assertEqual(self.cog.queues.get_queue(1, q)['lobby_info'], 'Instrucciones nuevas')
        for player in self.cog.queues.get_reservation(1, reservation)['players']:
            self.cog.queues.ready(1, reservation, player['user_id'], True, now=40)
        state = self.cog.queues.get_reservation(1, reservation)
        embed, _ = await self.cog._inhouse_lobby_display(1, state)
        self.assertIn('@\u200beveryone', embed.fields[-1]['value'])
        self.assertNotIn('Instrucciones nuevas', embed.fields[-1]['value'])
        with self.assertRaisesRegex(Exception, '400 characters'):
            self.cog.queues.set_lobby_info(1, q, 'x' * 401, 99)
        with self.assertRaisesRegex(Exception, 'Queue not found'):
            self.cog.queues.set_lobby_info(2, q, 'Otro servidor', 99)
        self.cog.queues.set_lobby_info(1, q, ' ', 99)
        self.assertEqual(self.cog.queues.get_queue(1, q)['lobby_info'], '')

    async def test_lobby_instructions_modal_rechecks_permissions(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueLobbyInfoModal
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        self.cog.inhouse_manage_action = AsyncMock()
        modal = QueueLobbyInfoModal(self.cog, 1, 5, 99, '')
        modal.instructions.value = 'Cread la partida privada'
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=False)),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        await modal.on_submit(interaction)
        self.cog.inhouse_manage_action.assert_not_awaited()
        interaction.user.guild_permissions.manage_guild = True
        await modal.on_submit(interaction)
        self.cog.inhouse_manage_action.assert_awaited_once_with(interaction, 5, 'lobby_info', 'Cread la partida privada', None)

    async def test_queue_role_picker_paginates_and_requires_admin(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueRoleView, QueueRoleSelect
        roles = [SimpleNamespace(id=1, name='@everyone')] + [SimpleNamespace(id=100 + i, name=f'Role {i:02}') for i in range(30)]
        guild = SimpleNamespace(id=1, roles=roles)
        view = QueueRoleView(self.cog, guild, 5, 99)
        self.assertEqual(len(view.role_select.options), 25)
        self.assertTrue(view.role_previous.disabled)
        self.assertFalse(view.role_next.disabled)
        interaction = SimpleNamespace(guild=guild, user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock(), defer=AsyncMock()))
        self.assertTrue(await view.interaction_check(interaction))
        await QueueRoleView.role_next(view, interaction, None)
        self.assertEqual(len(view.role_select.options), 5)
        self.assertTrue(view.role_next.disabled)
        view.role_select.view = view
        view.role_select.values = ['125']
        await QueueRoleSelect.callback(view.role_select, interaction)
        interaction.response.send_message.assert_awaited_once()
        view.scope = 'mid'
        self.cog.inhouse_manage_action = AsyncMock()
        await QueueRoleSelect.callback(view.role_select, interaction)
        self.cog.inhouse_manage_action.assert_awaited_once_with(interaction, 5, 'role', ('mid', 125), None)
        await QueueRoleView.role_clear(view, interaction, None)
        self.cog.inhouse_manage_action.assert_awaited_with(interaction, 5, 'role', ('mid', None), None)
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        interaction.user.guild_permissions.manage_guild = False
        self.assertFalse(await view.interaction_check(interaction))
        interaction.user.guild_permissions.manage_guild = True
        interaction.guild = SimpleNamespace(id=2)
        self.assertFalse(await view.interaction_check(interaction))

    async def test_queue_removal_requires_confirmation_and_cannot_repeat(self):
        await self.package.setup(self.bot)
        import discord
        from inhouses_lol.inhouse_ui import QueueRemoveView, QueueRemoveSelect, QueueRemoveConfirmView
        self.cog.bot.is_admin = AsyncMock(return_value=False)
        self.cog.inhouse_remove_player_interaction = AsyncMock()
        view = QueueRemoveView(self.cog, 1, 5, 99)
        selector = view.children[0]
        selector.view, selector.values = view, [SimpleNamespace(id=101)]
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      message=SimpleNamespace(edit=AsyncMock(side_effect=discord.HTTPException())),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        await QueueRemoveSelect.callback(selector, interaction)
        self.cog.inhouse_remove_player_interaction.assert_not_awaited()
        confirm = interaction.response.send_message.await_args.kwargs['view']
        self.assertIsInstance(confirm, QueueRemoveConfirmView)
        self.assertTrue(await confirm.interaction_check(interaction))
        await QueueRemoveConfirmView.confirm(confirm, interaction, None)
        await QueueRemoveConfirmView.confirm(confirm, interaction, None)
        self.cog.inhouse_remove_player_interaction.assert_awaited_once_with(interaction, 5, 101)
        interaction.user.guild_permissions.manage_guild = False
        self.assertFalse(await confirm.interaction_check(interaction))

    async def test_schedule_blocks_new_entries_and_matchmaking_without_removing_waiters(self):
        from datetime import datetime, timezone
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_schedule(1, q, 1, 540, 1020, 'UTC', 99)
        opened = int(datetime(2026, 1, 5, 10, tzinfo=timezone.utc).timestamp())
        closed = int(datetime(2026, 1, 5, 17, tzinfo=timezone.utc).timestamp())
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=opened+i)
        with self.assertRaisesRegex(Exception, 'scheduled hours'):
            self.cog.queues.join(1, q, 999, 'top', now=closed)
        with self.assertRaisesRegex(Exception, 'scheduled hours'):
            self.cog.queues.reserve(1, q, now=closed)
        self.assertEqual(len(self.cog.queues.get_queue(1, q)['entries']), 10)
        self.cog.queues.leave(1, q, 100)
        self.assertEqual(len(self.cog.queues.get_queue(1, q)['entries']), 9)
        self.cog.queues.initialize()
        self.assertEqual(self.cog.queues.get_queue(1, q)['schedule']['timezone'], 'UTC')
        self.cog.queues.set_schedule(1, q, None, None, None, None, 99)
        self.cog.queues.join(1, q, 999, 'top', now=closed)

    async def test_existing_ready_check_can_finish_after_schedule_closes(self):
        from datetime import datetime, timezone
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_schedule(1, q, 1, 540, 1020, 'UTC', 99)
        start = int(datetime(2026, 1, 5, 16, 59, 30, tzinfo=timezone.utc).timestamp())
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=start)
        rid = self.cog.queues.reserve(1, q, now=start)
        for player in self.cog.queues.get_reservation(1, rid)['players']:
            result = self.cog.queues.ready(1, rid, player['user_id'], True, now=start+45)
        self.assertEqual(self.cog.matches.get_match(1, result['match_id'])['status'], 'playing')

    async def test_schedule_modal_validates_before_applying(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueScheduleModal
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        modal = QueueScheduleModal(self.cog, 1, q, 99, None)
        modal.days.value, modal.start.value, modal.end.value, modal.zone.value = '1,8', '18:00', '22:00', 'UTC'
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        await modal.on_submit(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertIsNone(self.cog.queues.get_queue(1, q)['schedule'])

    async def test_mmr_modal_rejects_reversed_limits_before_mutation(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueMmrModal
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        modal = QueueMmrModal(self.cog, 1, q, 99, None, None)
        modal.minimum.value, modal.maximum.value = '1200', '1100'
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        await modal.on_submit(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertIsNone(self.cog.queues.get_queue(1, q)['min_mmr'])

    async def test_disabling_features_never_erases_waiting_preferences(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top', 'mid', True)
        before = self.cog.queues.get_queue(1, q)['entries']
        for feature in ('fill', 'secondary'):
            with self.assertRaisesRegex(Exception, 'update their queue preferences'):
                self.cog.queues.set_queue_feature(1, q, feature, False, 99)
        self.assertEqual(self.cog.queues.get_queue(1, q)['entries'], before)

    async def test_disabling_duos_expires_pending_invitation(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.join(1, q, 102, 'mid')
        invite = self.cog.queues.invite(1, q, 101, 102)
        self.cog.queues.set_invite_notice(1, invite, 55)
        expired = self.cog.queues.set_queue_feature(1, q, 'duo', False, 99)
        self.assertEqual(expired[0]['notice_message_id'], 55)
        with self.assertRaisesRegex(Exception, 'invitation is not available'):
            self.cog.queues.respond_invite(1, invite, 102, True)

    async def test_disabling_fill_racing_join_preserves_policy(self):
        import threading
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        barrier = threading.Barrier(2)
        def join():
            barrier.wait()
            try:
                self.cog.queues.join(1, q, 101, None, None, True)
            except Exception:
                pass
        def disable():
            barrier.wait()
            try:
                self.cog.queues.set_queue_feature(1, q, 'fill', False, 99)
            except Exception:
                pass
        await asyncio.gather(asyncio.to_thread(join), asyncio.to_thread(disable))
        queue = self.cog.queues.get_queue(1, q)
        self.assertFalse(not queue['allow_fill'] and any(entry['fill'] for entry in queue['entries']))

    async def test_manage_panel_requires_current_administrator(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueManageView
        self.bot.is_admin = AsyncMock(return_value=False)
        view = QueueManageView(self.cog, 1, 7, 99, True, False)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=False)),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        self.assertFalse(await view.interaction_check(interaction))
        interaction.response.send_message.assert_awaited_once()

    async def test_lobby_controls_reflect_result_state(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import InhouseLobbyView
        for state in ('none', 'pending', 'disputed', 'confirmed', 'void'):
            view = InhouseLobbyView(self.cog, state)
            self.assertEqual(view.winner_a.disabled, state != 'none')
            self.assertEqual(view.confirm.disabled, state != 'pending')

    async def test_personal_ranking_paginates_and_restricts_user(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouses import PersonalRankingView
        view = PersonalRankingView(self.cog, 1, 101, True)
        async def leaderboard_call(fn, *args):
            return [{}] if args[-1] < 20 else []
        self.cog._identity_call = leaderboard_call
        self.cog._inhouse_ranking_embed = AsyncMock(return_value=FakeEmbed())
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=101),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())
        self.assertTrue(await view.interaction_check(interaction))
        await view.change_page(interaction, 1)
        self.assertEqual(view.page, 1)
        self.assertTrue(view.next.disabled)
        self.assertFalse(view.previous.disabled)
        interaction.edit_original_response.assert_awaited_once()
        interaction.user.id = 102
        self.assertFalse(await view.interaction_check(interaction))

    async def test_lobby_shortcuts_are_private_and_use_match_rating_scope(self):
        await self.package.setup(self.bot)
        reservation = {'players': [{'user_id': 101}, {'user_id': 102}], 'rating_scope_id': 17}
        self.cog._inhouse_lobby_match = AsyncMock(return_value=reservation)
        self.cog._inhouse_profile_embed = AsyncMock(return_value=FakeEmbed())
        self.cog._inhouse_ranking_embed = AsyncMock(return_value=FakeEmbed())
        self.cog._inhouse_history_embed = AsyncMock(return_value=FakeEmbed())
        self.cog.ratings.leaderboard = lambda *args: []
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=101),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_lobby_shortcut(interaction, 'profile')
        self.cog._inhouse_profile_embed.assert_awaited_once_with(1, interaction.user, 17)
        await self.cog.inhouse_lobby_shortcut(interaction, 'ranking')
        self.cog._inhouse_ranking_embed.assert_awaited_once_with(1, 17, 0)
        self.assertEqual(interaction.followup.send.await_args.kwargs['view'].scope, 17)
        await self.cog.inhouse_lobby_shortcut(interaction, 'history')
        self.cog._inhouse_history_embed.assert_awaited_once_with(1, 101)
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        interaction.user.id = 103
        await self.cog.inhouse_lobby_shortcut(interaction, 'profile')
        self.assertIn('Only match participants', interaction.followup.send.await_args.kwargs['content'])
        self.assertEqual(self.cog._inhouse_profile_embed.await_count, 1)

    async def test_lobby_shortcut_rejects_stale_thread_and_answers_error(self):
        await self.package.setup(self.bot)
        from inhouses_lol.queue_store import QueueError
        self.cog._inhouse_lobby_match = AsyncMock(side_effect=QueueError('Use this in the private inhouse lobby'))
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=101),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_lobby_shortcut(interaction, 'history')
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertIn('private inhouse lobby', interaction.followup.send.await_args.kwargs['content'])

    async def test_history_distinguishes_victory_defeat_and_pending(self):
        await self.package.setup(self.bot)
        rows = [dict(id=i, result_state=state, winner=winner, side='a', lane='mid', duration_seconds=None, player_stats=None)
                for i, state, winner in [(1, 'confirmed', 'a'), (2, 'confirmed', 'b'), (3, 'pending', None), (4, 'void', None)]]
        self.cog.matches.player_history = lambda *args: rows
        from inhouses_lol import inhouses
        with patch.object(inhouses.discord, 'Embed', side_effect=lambda **kwargs: SimpleNamespace(**kwargs)):
            embed = await self.cog._inhouse_history_embed(1, 101)
        for label in ('Victoria', 'Derrota', 'Resultado pendiente', 'Anulada'):
            self.assertIn(label, embed.description)

    async def test_delete_discord_failures_do_not_undo_database(self):
        await self.package.setup(self.bot)
        import discord
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        message = SimpleNamespace(delete=AsyncMock(side_effect=discord.HTTPException()), edit=AsyncMock(side_effect=discord.HTTPException()))
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
        guild = SimpleNamespace(id=1, get_channel=lambda _: channel)
        failures = await self.cog._inhouse_delete_queue(guild, q, 99)
        self.assertEqual(failures, ['panel'])
        self.assertEqual(self.cog.queues.list_queues(1), [])
        message.edit.assert_awaited_once()

    async def test_restore_reuses_existing_panel_and_serializes_retries(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        message = SimpleNamespace(id=123, edit=AsyncMock())
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message), send=AsyncMock())
        guild = SimpleNamespace(id=1, get_channel=lambda _: channel)
        result = await asyncio.gather(self.cog._inhouse_restore_queue(guild, q), self.cog._inhouse_restore_queue(guild, q))
        self.assertEqual(result, [123, 123])
        self.assertEqual(message.edit.await_count, 2)
        channel.send.assert_not_awaited()
        self.assertEqual(self.cog.queues.get_queue(1, q)['message_id'], 123)

    async def test_restore_recreates_only_missing_panel_and_preserves_state_on_failure(self):
        await self.package.setup(self.bot)
        import discord
        from inhouses_lol.queue_store import QueueError
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        replacement = SimpleNamespace(id=456, edit=AsyncMock())
        channel = SimpleNamespace(fetch_message=AsyncMock(side_effect=discord.NotFound()), send=AsyncMock(return_value=replacement))
        guild = SimpleNamespace(id=1, get_channel=lambda _: channel)
        self.assertEqual(await self.cog._inhouse_restore_queue(guild, q), 456)
        self.assertEqual(self.cog.queues.get_queue(1, q)['message_id'], 456)
        channel.fetch_message.side_effect = discord.HTTPException()
        channel.send.reset_mock()
        with self.assertRaises(discord.HTTPException):
            await self.cog._inhouse_restore_queue(guild, q)
        channel.send.assert_not_awaited()
        self.assertEqual(self.cog.queues.get_queue(1, q)['message_id'], 456)
        channel.fetch_message.side_effect = discord.NotFound()
        with patch.object(self.cog.queues, 'restore_message', side_effect=QueueError('Queue changed during recovery; retry')):
            with self.assertRaises(QueueError):
                await self.cog._inhouse_restore_queue(guild, q)
        replacement.edit.assert_awaited_once_with(view=None)
        self.assertEqual(self.cog.queues.get_queue(1, q)['message_id'], 456)

    async def test_delete_panel_success_and_edit_fallback(self):
        await self.package.setup(self.bot)
        import discord
        for fail_delete in (False, True):
            q = self.cog.queues.create_queue(1, 'Queue', 10)
            self.cog.queues.set_message(1, q, 123)
            message = SimpleNamespace(delete=AsyncMock(side_effect=discord.HTTPException() if fail_delete else None), edit=AsyncMock())
            channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
            guild = SimpleNamespace(id=1, get_channel=lambda _: channel)
            self.assertEqual(await self.cog._inhouse_delete_queue(guild, q, 99), [])
            message.delete.assert_awaited_once()
            self.assertEqual(message.edit.await_count, int(fail_delete))

    async def test_player_and_admin_lists_show_correct_queues(self):
        await self.package.setup(self.bot)
        import discord
        opened = self.cog.queues.create_queue(1, 'OpenQueue', 10)
        closed = self.cog.queues.create_queue(1, 'ClosedQueue', 11)
        removed = self.cog.queues.create_queue(1, 'DeletedQueue', 12)
        self.cog.queues.configure(1, closed, False)
        self.cog.queues.delete_queue(1, removed, 99)
        self.cog._reply = AsyncMock()
        guild = SimpleNamespace(id=1)
        ctx = SimpleNamespace(guild=guild, author=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True)))
        with patch.object(discord, 'Embed', side_effect=lambda **kw: SimpleNamespace(**kw)):
            await self.cog.inhouse_list(ctx)
            description = self.cog._reply.await_args.kwargs['embed'].description
            self.assertIn('OpenQueue', description)
            self.assertNotIn('ClosedQueue', description)
            await self.cog.inhouse_admin_list(ctx)
            description = self.cog._reply.await_args.kwargs['embed'].description
            self.assertIn('OpenQueue', description)
            self.assertIn('ClosedQueue', description)
            self.assertNotIn('DeletedQueue', description)
            self.assertIn('Jugadores: 0/10', description)
            self.assertIn('MMR: Global', description)
            self.assertIn('Tiempo para confirmar una partida: 120 segundos', description)

    async def test_delete_cancels_ready_and_releases_players(self):
        import sqlite3
        from contextlib import closing
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=50)
        player = self.cog.queues.get_reservation(1, reservation)['players'][0]['user_id']
        self.cog.queues.ready(1, reservation, player, True, now=51)
        self.cog.queues.delete_queue(1, q, 99)
        self.assertEqual(self.cog.queues.get_reservation(1, reservation)['status'], 'cancelled')
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inhouse_active_players').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM inhouse_entries').fetchone()[0], 0)

    async def test_confirmation_rechecks_permissions_and_owner(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouses import DeleteQueueView
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.bot.is_admin = AsyncMock(return_value=False)
        view = DeleteQueueView(self.cog, 1, q, 99)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=False)),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await type(view).confirm(view, interaction, None)
        interaction.response.send_message.assert_awaited_once()
        self.assertEqual(len(self.cog.queues.list_queues(1)), 1)

    async def test_admin_removes_waiting_player_and_audits_without_crossing_guilds(self):
        import sqlite3
        from contextlib import closing
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.join(1, q, 102, 'mid')
        invitation = self.cog.queues.invite(1, q, 101, 102)
        self.cog.queues.respond_invite(1, invitation, 102, True)
        with self.assertRaises(Exception):
            self.cog.queues.remove_player(2, q, 101, 99)
        result = self.cog.queues.remove_player(1, q, 101, 99)
        self.assertIsNone(result['reservation'])
        remaining = self.cog.queues.get_queue(1, q)['entries']
        self.assertEqual([(p['user_id'], p['duo_id']) for p in remaining], [(102, None)])
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute("SELECT actor_id,subject_id FROM moderation_actions WHERE action='queue_remove'").fetchone(), (99, 101))
        self.cog.moderation.delete_user(101)
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute("SELECT subject_id,reason FROM moderation_actions WHERE action='queue_remove'").fetchone(), (None, ''))

    async def test_admin_removal_cancels_ready_and_never_removes_started_match(self):
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, rid)['players']
        for player in players[:3]:
            self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        removed = players[0]['user_id']
        result = self.cog.queues.remove_player(1, q, removed, 99)
        self.assertEqual(result['reservation']['id'], rid)
        self.assertEqual(self.cog.queues.get_reservation(1, rid)['status'], 'cancelled')
        self.assertEqual({p['user_id'] for p in self.cog.queues.get_queue(1, q)['entries']}, {players[1]['user_id'], players[2]['user_id']})
        for player in players:
            self.cog.queues.join(1, q, player['user_id'], player['lane'], now=60)
        rid = self.cog.queues.reserve(1, q, now=70)
        players = self.cog.queues.get_reservation(1, rid)['players']
        for player in players:
            outcome = self.cog.queues.ready(1, rid, player['user_id'], True, now=71)
        with self.assertRaisesRegex(Exception, 'not waiting'):
            self.cog.queues.remove_player(1, q, players[0]['user_id'], 99)
        self.assertEqual(self.cog.matches.get_match(1, outcome['match_id'])['status'], 'playing')

    async def test_admin_removal_racing_ready_does_not_change_started_lineup(self):
        import threading
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        rid = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, rid)['players']
        for player in players[:-1]:
            self.cog.queues.ready(1, rid, player['user_id'], True, now=51)
        barrier = threading.Barrier(2)
        def finish():
            barrier.wait()
            try:
                self.cog.queues.ready(1, rid, players[-1]['user_id'], True, now=52)
            except Exception:
                pass
        def remove():
            barrier.wait()
            try:
                self.cog.queues.remove_player(1, q, players[0]['user_id'], 99)
            except Exception:
                pass
        await asyncio.gather(asyncio.to_thread(finish), asyncio.to_thread(remove))
        reservation = self.cog.queues.get_reservation(1, rid)
        if reservation['status'] == 'started':
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(self.cog.identity.path)) as db:
                users = {row[0] for row in db.execute('SELECT user_id FROM match_lineups WHERE game_id=?', (reservation['match_id'],))}
            self.assertEqual(users, {row['user_id'] for row in players})
        else:
            self.assertEqual(reservation['status'], 'cancelled')
            self.assertNotIn(players[0]['user_id'], {row['user_id'] for row in self.cog.queues.get_queue(1, q)['entries']})

    async def test_admin_remove_selector_requires_owner_and_current_permissions(self):
        await self.package.setup(self.bot)
        from inhouses_lol.inhouse_ui import QueueRemoveView
        self.bot.is_admin = AsyncMock(return_value=False)
        view = QueueRemoveView(self.cog, 1, 7, 99)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      user=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=False)),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        self.assertFalse(await view.interaction_check(interaction))
        interaction.user.guild_permissions.manage_guild = True
        self.assertTrue(await view.interaction_check(interaction))
        interaction.user.id = 100
        self.assertFalse(await view.interaction_check(interaction))

    async def test_admin_remove_reports_discord_failure_after_saving(self):
        await self.package.setup(self.bot)
        import discord
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.join(1, q, 101, 'top')
        self.cog.queues.join(1, q, 102, 'mid')
        invite = self.cog.queues.invite(1, q, 101, 102)
        self.cog.queues.set_invite_notice(1, invite, 55)
        message = SimpleNamespace(edit=AsyncMock(side_effect=discord.HTTPException()))
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
        guild = SimpleNamespace(id=1, get_channel=lambda _: channel)
        self.cog._refresh_inhouse_queue = AsyncMock(return_value=True)
        self.cog._inhouse_try_reserve = AsyncMock()
        failures = await self.cog._inhouse_remove_player(guild, q, 101, 99)
        self.assertEqual(failures, [55])
        self.assertEqual([p['user_id'] for p in self.cog.queues.get_queue(1, q)['entries']], [102])

    async def test_delete_command_denies_non_admin_before_confirmation(self):
        await self.package.setup(self.bot)
        self.bot.is_admin = AsyncMock(return_value=False)
        self.cog._reply = AsyncMock()
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=False)))
        await self.cog.inhouse_delete(ctx, q)
        self.cog._reply.assert_awaited_once()
        self.assertNotIn('view', self.cog._reply.await_args.kwargs)
        self.assertEqual(len(self.cog.queues.list_queues(1)), 1)

    async def test_wizard_opens_only_for_admin_and_does_not_create_queue(self):
        await self.package.setup(self.bot)
        self.cog._reply = AsyncMock()
        channel = SimpleNamespace(id=10, mention='<#10>')
        author = SimpleNamespace(id=99, guild_permissions=SimpleNamespace(manage_guild=True))
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1), channel=channel, author=author)
        await self.cog.inhouse_wizard(ctx)
        from inhouses_lol.inhouse_ui import SetupView
        self.assertIsInstance(self.cog._reply.await_args.kwargs['view'], SetupView)
        self.assertEqual(self.cog.queues.list_queues(1), [])
        author.guild_permissions.manage_guild = False
        self.bot.is_admin = AsyncMock(return_value=False)
        await self.cog.inhouse_wizard(ctx)
        self.assertNotIn('view', self.cog._reply.await_args.kwargs)

    async def test_upgrade_v4_adds_soft_delete_without_losing_queues(self):
        import sqlite3
        from contextlib import closing
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Existing', 10)
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            db.execute('ALTER TABLE inhouse_reservations DROP COLUMN lobby_info')
            db.execute('DROP TABLE inhouse_queue_roles')
            db.execute('DROP TABLE inhouse_queue_schedule')
            for name in ('min_mmr', 'max_mmr', 'allow_duo', 'allow_fill', 'allow_secondary', 'lobby_info', 'suspended', 'config_revision'):
                db.execute(f'ALTER TABLE inhouse_queues DROP COLUMN {name}')
            db.execute('ALTER TABLE inhouse_queues DROP COLUMN deleted')
            db.execute('UPDATE inhouse_schema SET version=4')
            db.commit()
        self.cog.queues.initialize()
        self.assertEqual(self.cog.queues.get_queue(1, q)['deleted'], 0)
        self.cog.queues.initialize()

    async def test_refresh_updates_button_state_and_reports_failure(self):
        await self.package.setup(self.bot)
        import discord
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        self.cog.queues.set_message(1, q, 123)
        self.cog.queues.configure(1, q, False)
        message = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
        guild = SimpleNamespace(id=1, get_channel=lambda _: channel)
        self.assertTrue(await self.cog._refresh_inhouse_queue(guild, q))
        self.assertTrue(message.edit.await_args.kwargs['view'].join.disabled)
        self.cog.queues.configure(1, q, True)
        self.assertTrue(await self.cog._refresh_inhouse_queue(guild, q))
        self.assertFalse(message.edit.await_args.kwargs['view'].join.disabled)
        message.edit.side_effect = discord.HTTPException()
        self.assertFalse(await self.cog._refresh_inhouse_queue(guild, q))

    async def test_queue_delete_and_join_are_serialized(self):
        import threading
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        barrier = threading.Barrier(2)
        def join():
            barrier.wait()
            try:
                self.cog.queues.join(1, q, 101, 'top')
            except Exception:
                pass
        def delete():
            barrier.wait()
            self.cog.queues.delete_queue(1, q, 99)
        await asyncio.gather(asyncio.to_thread(join), asyncio.to_thread(delete))
        self.assertEqual(self.cog.queues.list_queues(1), [])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.cog.identity.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inhouse_entries WHERE queue_id=?', (q,)).fetchone()[0], 0)

    async def test_delete_racing_last_ready_never_orphans_a_match(self):
        import threading
        await self.package.setup(self.bot)
        q = self.cog.queues.create_queue(1, 'Queue', 10)
        for i, lane in enumerate(('top','jungle','mid','adc','support') * 2):
            self.cog.queues.join(1, q, 100+i, lane, now=10+i)
        reservation = self.cog.queues.reserve(1, q, now=50)
        players = self.cog.queues.get_reservation(1, reservation)['players']
        for player in players[:-1]:
            self.cog.queues.ready(1, reservation, player['user_id'], True, now=51)
        barrier = threading.Barrier(2)
        def finish():
            barrier.wait()
            try:
                self.cog.queues.ready(1, reservation, players[-1]['user_id'], True, now=52)
            except Exception:
                pass
        def delete():
            barrier.wait()
            try:
                self.cog.queues.delete_queue(1, q, 99)
            except Exception:
                pass
        await asyncio.gather(asyncio.to_thread(finish), asyncio.to_thread(delete))
        current = self.cog.queues.get_reservation(1, reservation)
        if current['status'] == 'started':
            self.assertEqual(self.cog.matches.get_match(1, current['match_id'])['status'], 'playing')
            self.assertEqual(len(self.cog.queues.list_queues(1)), 1)
        else:
            self.assertEqual(current['status'], 'cancelled')
            self.assertEqual(self.cog.queues.list_queues(1), [])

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

    async def test_inhouseset_relies_on_red_autohelp_once(self):
        await self.package.setup(self.bot)
        ctx = SimpleNamespace(invoked_subcommand=None, send_help=AsyncMock())
        # Red's Group invokes the callback and then sends automatic help.
        await self.cog.inhouseset(ctx)
        await ctx.send_help()
        ctx.send_help.assert_awaited_once()

    async def test_inhouseset_does_not_send_help_for_subcommands(self):
        await self.package.setup(self.bot)
        ctx = SimpleNamespace(invoked_subcommand=object(), send_help=AsyncMock())
        await self.cog.inhouseset(ctx)
        ctx.send_help.assert_not_awaited()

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
            self.assertEqual(db.execute("SELECT allow_duo,allow_fill,allow_secondary,min_mmr,max_mmr FROM inhouse_queues").fetchone(), (1, 1, 1, None, None))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inhouse_queue_schedule").fetchone()[0], 0)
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
        self.assertFalse(panel.edit.await_args.kwargs['view'].confirm.disabled)
        confirmation = SimpleNamespace(guild=guild, channel=thread, user=SimpleNamespace(id=opponent), id=112,
                                      followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.inhouse_result_decision(confirmation, True)
        confirmation.followup.send.assert_awaited_once()
        self.assertTrue(panel.edit.await_args.kwargs['view'].confirm.disabled)
        self.assertEqual(self.cog.matches.get_match(1, reservation["match_id"])["winner"], "a")
        self.assertEqual(self.cog.ratings.profile(1, actor, 0, 0)["games"], 1)
        await self.cog._inhouse_open_lobby(guild, reservation['id'])
        self.assertTrue(panel.edit.await_args.kwargs['view'].confirm.disabled)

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
