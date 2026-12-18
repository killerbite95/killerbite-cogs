"""Regression tests for legacy and independent Scrim publication IDs."""
import ast
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_scrims_legacy import ConfigValue, load_method
from test_training_store import module as training_module

SOURCE = Path(__file__).resolve().parents[1] / "scrims_lol" / "scrims_lol.py"


def load_function(name):
    root = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(n for n in root.body if isinstance(n, ast.FunctionDef) and n.name == name)
    module = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    scope = {}
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope[name]


parse_id = load_function("_publication_id")


class Embed:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class NamespaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = training_module.TrainingStore(Path(tmp.name) / "test.db")
        self.store.initialize()
        self.store.create_post(1, 10, 4, 9999999999, {"side": "open", "looks_for": "open"}, now=1)
        self.guild = SimpleNamespace(id=1)
        self.ctx = SimpleNamespace(author=SimpleNamespace(id=10), defer=AsyncMock(), clean_prefix="/")
        legacy = ConfigValue({"1": {"id": 1, "status": "open", "start": 9999999999, "side": {"label": "A"}, "looks_for": "open"}})
        async def call(function, *args):
            return function(*args)
        self.cog = SimpleNamespace(_require_guild=AsyncMock(return_value=self.guild), _reply=AsyncMock(),
                                   config=SimpleNamespace(guild=lambda guild: SimpleNamespace(scrims=legacy)),
                                   training=self.store, _identity_call=call, bot=SimpleNamespace(is_mod=AsyncMock(return_value=False)),
                                   _sync_closed_training_post=AsyncMock(return_value=True))
        helper = load_method("_legacy_publication_id", {"_publication_id": parse_id, "_": lambda s: s})
        self.cog._legacy_publication_id = helper.__get__(self.cog)

    def test_strict_ids(self):
        for value in ("1", "S-1", "L-0", "L--1", "L-１", "L-" + "9" * 19):
            self.assertIsNone(parse_id(value, "L"), value)
        self.assertEqual(parse_id("l-1", "L"), 1)
        self.assertIsNone(parse_id("L-1", "S"))

    async def test_list_identifies_both_colliding_ids(self):
        globals_ = {"_": lambda s: s, "discord": SimpleNamespace(Embed=Embed), "COLOR_TEAM": 1,
                    "_side_kind_label": lambda s: s, "_fmt_relative": str, "List": list}
        method = load_method("scrims_list", globals_)
        await method(self.cog, self.ctx)
        text = self.cog._reply.await_args.kwargs["embed"].description
        self.assertIn("Legacy Scrim L-1", text)
        self.assertIn("New Scrim S-1", text)

    async def test_all_legacy_commands_reject_unqualified_and_new_ids(self):
        self.cog._get_scrim = AsyncMock()
        for name in ("apply_join", "apply_leave", "apply_close", "apply_cancel", "can_manage"):
            setattr(self.cog, name, AsyncMock())
        for name, extras in (("scrims_info", ()), ("scrims_join", ("side", "top")),
                             ("scrims_leave", ()), ("scrims_close", ("1-0",)),
                             ("scrims_cancel", ()), ("scrims_photo", (1, None))):
            method = load_method(name, {"_": lambda s: s})
            for value in ("1", "S-1"):
                with self.subTest(command=name, value=value):
                    await method(self.cog, self.ctx, value, *extras)
        self.cog._get_scrim.assert_not_awaited()
        for name in ("apply_join", "apply_leave", "apply_close", "apply_cancel", "can_manage"):
            getattr(self.cog, name).assert_not_awaited()
        self.assertEqual(self.store.get_post(1, 1)["status"], "open")

    async def test_matching_ids_route_to_correct_store(self):
        self.cog._get_scrim = AsyncMock(return_value={"id": 1, "side": {"label": "legacy"}})
        self.cog._scrim_embed = lambda guild, scrim: scrim
        old_info = load_method("scrims_info", {"_": lambda s: s})
        await old_info(self.cog, self.ctx, "L-1")
        self.cog._get_scrim.assert_awaited_once_with(self.guild, 1)
        new_info = load_method("training_info", {"_": lambda s: s, "_publication_id": parse_id,
                                                 "TrainingError": training_module.TrainingError, "sqlite3": sqlite3})
        await new_info(self.cog, self.ctx, "S-1")
        self.assertIn("Scrim S-1", self.cog._reply.await_args.args[1])
        cancel = load_method("training_cancel", {"_": lambda s: s, "_publication_id": parse_id,
                                                  "TrainingError": training_module.TrainingError, "sqlite3": sqlite3, "log": __import__("logging").getLogger("test")})
        await cancel(self.cog, self.ctx, "L-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "open")
        await cancel(self.cog, self.ctx, "S-1")
        self.assertEqual(self.store.get_post(1, 1)["status"], "cancelled")
        self.assertEqual((await self.cog.config.guild(self.guild).scrims())["1"]["status"], "open")

    async def test_legacy_actions_accept_explicit_legacy_id(self):
        for name in ("apply_join", "apply_leave", "apply_close", "apply_cancel"):
            setattr(self.cog, name, AsyncMock(return_value=(True, "ok")))
        for command, action, extras in (("scrims_join", "apply_join", ("side", "top")),
                                        ("scrims_leave", "apply_leave", ()),
                                        ("scrims_close", "apply_close", ("1-0",)),
                                        ("scrims_cancel", "apply_cancel", ())):
            with self.subTest(command=command):
                await load_method(command, {"_": lambda s: s})(self.cog, self.ctx, "L-1", *extras)
                self.assertEqual(getattr(self.cog, action).await_args.args[1], 1)
        self.assertEqual(self.store.get_post(1, 1)["status"], "open")

    def test_help_namespaces_and_flows(self):
        root = ast.parse(SOURCE.read_text(encoding="utf-8"))
        cog = next(n for n in root.body if isinstance(n, ast.ClassDef) and n.name == "ScrimsLoL")
        help_method = next(n for n in cog.body if isinstance(n, ast.FunctionDef) and n.name == "_scrims_help_text")
        help_method.decorator_list = []
        help_method.returns = None
        for arg in help_method.args.args:
            arg.annotation = None
        scope = {"_": lambda s: s, "_scrims_path": lambda ctx, *parts: "/scrims " + " ".join(parts)}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[help_method], type_ignores=[])), str(SOURCE), "exec"), scope)
        text = scope["_scrims_help_text"](None, self.ctx)
        for fragment in ("S-1", "L-1", "/scrims training info", "/scrims training cancel", "/scrims info"):
            self.assertIn(fragment, text)
