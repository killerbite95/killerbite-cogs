import importlib.util
from contextlib import closing
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


SPEC = importlib.util.spec_from_file_location("scrims_identity_store", Path(__file__).resolve().parents[1] / "scrims_lol" / "identity_store.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class IdentityStoreTests(unittest.TestCase):
    def test_account_ids_not_reused_after_delete(self):
        old = self.store.add_account(1, 2, "Old#EUW")
        self.store.delete_user(2)
        new = self.store.add_account(1, 2, "New#EUW")
        self.assertNotEqual(old, new)
        with self.assertRaises(ValueError):
            self.store.rename_account(1, 2, old, "Stale#EUW")

    def test_v2_migration_preserves_existing_account_and_sequence(self):
        account = self.store.add_account(1, 2, "Existing#EUW")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE identity_events")
            db.execute("DROP TABLE account_ids")
            db.execute("PRAGMA user_version=2")
            db.commit()
        self.store.initialize()
        self.assertEqual(self.store.list_profile(1, 2)["accounts"][0][0], account)
        self.store.delete_user(2)
        self.assertGreater(self.store.add_account(1, 2, "New#EUW"), account)

    def test_identity_audit_tracks_changes_and_is_deleted_with_user(self):
        account = self.store.add_account(1, 2, "Old#EUW")
        self.store.rename_account(1, 2, account, "New#EUW")
        self.store.add_alias(1, 2, "Alias")
        self.store.remove_alias(1, 2, "Alias")
        events = self.store.list_events(1, 2)
        self.assertTrue(all(event[0] == 2 for event in events))
        self.assertIn(("account_renamed", account, "Old#EUW", "New#EUW"), [event[1:5] for event in events])
        self.assertIn(("alias_removed", None, "Alias", None), [event[1:5] for event in events])
        self.store.delete_user(2)
        self.assertEqual(self.store.list_events(1, 2), [])

    def test_staff_identity_edit_records_actor_and_deletion_redacts_actor(self):
        account = self.store.add_account(1, 2, "Old#EUW", actor_id=99)
        self.store.rename_account(1, 2, account, "New#EUW", actor_id=99)
        self.assertTrue(all(event[0] == 99 for event in self.store.list_events(1, 2)))
        self.store.delete_user(99)
        self.assertTrue(all(event[0] == 0 for event in self.store.list_events(1, 2)))

    def test_original_unicode_is_preserved_and_normalized_for_comparison(self):
        self.store.add_account(1, 2, "Ａbc#EUW")
        self.assertEqual(self.store.list_profile(1, 2)["accounts"][0][1], "Ａbc#EUW")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_account(1, 3, "Abc#EUW")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "identities.sqlite3"
        self.store = MODULE.IdentityStore(self.path)
        self.store.initialize()

    def test_migration_is_idempotent_and_rejects_newer_version(self):
        self.store.add_account(1, 2, "Player#EUW")
        self.store.initialize()
        self.assertEqual(self.store.list_profile(1, 2)["accounts"][0][1], "Player#EUW")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaises(RuntimeError):
            self.store.initialize()

    def test_identity_guild_isolation_duplicates_and_rename_history(self):
        account = self.store.add_account(1, 2, "Player#EUW")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_account(1, 3, "player#euw")
        self.store.add_account(2, 3, "player#euw")
        with self.assertRaises(ValueError):
            self.store.rename_account(2, 2, account, "Other#EUW")
        self.store.rename_account(1, 2, account, "New#EUW")
        with closing(sqlite3.connect(self.path)) as db:
            history = db.execute("SELECT name FROM account_names WHERE account_id=? ORDER BY id", (account,)).fetchall()
        self.assertEqual(history, [("Player#EUW",), ("New#EUW",)])
        self.assertEqual(self.store.list_profile(1, 3)["accounts"], [])

    def test_primary_retirement_alias_and_deletion(self):
        first = self.store.add_account(1, 2, "First#EUW")
        second = self.store.add_account(1, 2, "Second#EUW")
        self.store.add_alias(1, 2, "A name")
        self.store.set_primary(1, 2, second)
        self.store.retire_account(1, 2, second)
        self.assertEqual(self.store.list_profile(1, 2)["accounts"], [(first, "First#EUW", 1)])
        self.assertEqual(self.store.list_profile(1, 2)["aliases"], ["A name"])
        self.store.delete_user(2)
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("players", "accounts", "account_names", "aliases"):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_backup_restore_and_overwrite_refusal(self):
        self.store.add_account(1, 2, "Player#EUW")
        backup = Path(self.tmp.name) / "backup.sqlite3"
        self.store.backup(backup)
        self.store.rename_account(1, 2, 1, "Changed#EUW")
        with self.assertRaises(ValueError):
            self.store.backup(backup)
        restored = Path(self.tmp.name) / "restored.sqlite3"
        with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(restored)) as destination:
            source.backup(destination)
        self.assertEqual(MODULE.IdentityStore(restored).list_profile(1, 2)["accounts"][0][1], "Player#EUW")

    def test_conflicting_migration_rolls_back(self):
        path = Path(self.tmp.name) / "old.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE players (legacy TEXT)")
            db.commit()
        with self.assertRaises(sqlite3.OperationalError):
            MODULE.IdentityStore(path).initialize()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("players",)])

    def test_simultaneous_duplicate_registration_has_one_winner(self):
        def claim(user_id):
            try:
                self.store.add_account(1, user_id, "Same#EUW")
                return "ok"
            except sqlite3.IntegrityError:
                return "duplicate"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(claim, (10, 11))), ["ok", "duplicate"])

    def test_normalization_and_alias_ambiguity(self):
        account = self.store.add_account(1, 2, "Ｆａｋｅｒ # EUW")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_account(1, 3, "faker#euw")
        self.store.add_alias(1, 2, "  Player  ")
        self.store.add_alias(1, 3, "player")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_alias(1, 2, "Ｐｌａｙｅｒ")
        self.store.rename_account(1, 2, account, "Ｆａｋｅｒ # EUW")
        self.assertEqual(len(self.store.list_profile(1, 2)["history"]), 1)
        self.store.remove_alias(1, 2, "PLAYER")
        self.assertEqual(self.store.list_profile(1, 3)["aliases"], ["player"])

    def test_failed_rename_and_primary_update_leave_profile_unchanged(self):
        first = self.store.add_account(1, 2, "First#EUW")
        self.store.add_account(1, 3, "Other#EUW")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.rename_account(1, 2, first, "Other # EUW")
        with self.assertRaises(ValueError):
            self.store.set_primary(1, 2, 999)
        self.assertEqual(self.store.list_profile(1, 2)["accounts"], [(first, "First#EUW", 1)])
        self.assertEqual(self.store.list_profile(1, 2)["history"], [(first, "First#EUW")])

    def test_delete_user_across_guilds_preserves_others(self):
        self.store.add_account(1, 2, "First#EUW")
        self.store.add_account(2, 2, "Second#EUW")
        self.store.add_account(1, 3, "Other#EUW")
        self.store.delete_user(2)
        self.assertEqual(self.store.list_profile(1, 2)["accounts"], [])
        self.assertEqual(self.store.list_profile(2, 2)["accounts"], [])
        self.assertEqual(len(self.store.list_profile(1, 3)["accounts"]), 1)

    def test_migration_from_v1_rolls_back_on_normalized_collision(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE identity_events")
            db.execute("DROP TABLE account_ids")
            db.execute("INSERT INTO players VALUES (1, 2)")
            db.execute("INSERT INTO players VALUES (1, 3)")
            db.execute("INSERT INTO accounts(guild_id,user_id,riot_id,normalized) VALUES (1,2,'Name # Tag','name # tag')")
            db.execute("INSERT INTO accounts(guild_id,user_id,riot_id,normalized) VALUES (1,3,'Name#Tag','name#tag')")
            db.execute("PRAGMA user_version=1")
            db.commit()
        with self.assertRaises(ValueError):
            self.store.initialize()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT normalized FROM accounts ORDER BY id").fetchall(), [("name # tag",), ("name#tag",)])

    def test_migration_from_v1_normalizes_and_preserves_history(self):
        account = self.store.add_account(1, 2, "Name # Tag")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE identity_events")
            db.execute("DROP TABLE account_ids")
            db.execute("UPDATE accounts SET normalized='name # tag' WHERE id=?", (account,))
            db.execute("PRAGMA user_version=1")
            db.commit()
        self.store.initialize()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_account(1, 3, "name#tag")
        self.assertEqual(self.store.list_profile(1, 2)["history"], [(account, "Name # Tag")])

    def test_invalid_ids_and_last_account_retirement(self):
        for value in ("", "name", "name#", "#tag", "a#b#c", "name\n#tag", "x" * 101 + "#tag"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.add_account(1, 2, value)
        account = self.store.add_account(1, 2, "Name#Tag")
        self.store.retire_account(1, 2, account)
        self.assertEqual(self.store.list_profile(1, 2)["accounts"], [])
        self.assertEqual(self.store.list_profile(1, 2)["history"], [(account, "Name#Tag")])
        new = self.store.add_account(1, 2, "Another#Tag")
        self.assertEqual(self.store.list_profile(1, 2)["accounts"], [(new, "Another#Tag", 1)])


if __name__ == "__main__":
    unittest.main()
