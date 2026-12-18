"""SQLite storage for guild-scoped player identities.

Connections are short-lived so callers may run each operation in a worker thread.
Legacy scrim data remains in Red Config; this store never migrates or alters it.
"""

import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path


SCHEMA_VERSION = 3


def normalize_name(value):
    value = value.strip()
    if not value or len(value) > 100 or any(ord(char) < 32 for char in value):
        raise ValueError("Invalid name")
    return value, unicodedata.normalize("NFKC", value).casefold()


def riot_id(value):
    display, key = normalize_name(value)
    normalized = unicodedata.normalize("NFKC", display)
    if normalized.count("#") != 1 or not all(part.strip() for part in normalized.split("#")):
        raise ValueError("Riot ID must contain a name and a tag separated by #")
    name, tag = (part.strip() for part in normalized.split("#"))
    return display, (name + "#" + tag).casefold()


class IdentityStore:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise RuntimeError("Database schema is newer than this cog")
                if version == 0:
                    for statement in (
                        "CREATE TABLE players (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (guild_id, user_id))",
                        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, riot_id TEXT NOT NULL, normalized TEXT NOT NULL, is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0, 1)), active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(guild_id, user_id) REFERENCES players(guild_id, user_id) ON DELETE CASCADE)",
                        "CREATE UNIQUE INDEX account_current_per_guild ON accounts(guild_id, normalized) WHERE active = 1",
                        "CREATE UNIQUE INDEX one_primary_account ON accounts(guild_id, user_id) WHERE active = 1 AND is_primary = 1",
                        "CREATE TABLE account_names (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE, name TEXT NOT NULL, normalized TEXT NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
                        "CREATE TABLE aliases (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT NOT NULL, normalized TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(guild_id, user_id, normalized), FOREIGN KEY(guild_id, user_id) REFERENCES players(guild_id, user_id) ON DELETE CASCADE)",
                    ):
                        db.execute(statement)
                    db.execute("PRAGMA user_version = 1")
                    version = 1
                if version == 1:
                    accounts = db.execute("SELECT id, guild_id, riot_id, active FROM accounts").fetchall()
                    seen = set()
                    normalized = []
                    for account_id, guild_id, name, active in accounts:
                        _, key = riot_id(name)
                        if active and (guild_id, key) in seen:
                            raise ValueError("Conflicting Riot IDs must be resolved before migration")
                        if active:
                            seen.add((guild_id, key))
                        normalized.append((account_id, key))
                    for account_id, _ in normalized:
                        db.execute("UPDATE accounts SET normalized=? WHERE id=?", ("\x00migration:" + str(account_id), account_id))
                    for account_id, key in normalized:
                        db.execute("UPDATE accounts SET normalized=? WHERE id=?", (key, account_id))
                    for row_id, name in db.execute("SELECT id, name FROM account_names").fetchall():
                        _, key = riot_id(name)
                        db.execute("UPDATE account_names SET normalized=? WHERE id=?", (key, row_id))
                    db.execute("PRAGMA user_version = 2")
                    version = 2
                if version == 2:
                    db.execute("CREATE TABLE account_ids (id INTEGER PRIMARY KEY AUTOINCREMENT)")
                    maximum = db.execute("SELECT MAX(id) FROM accounts").fetchone()[0]
                    if maximum is not None:
                        db.execute("INSERT INTO account_ids(id) VALUES (?)", (maximum,))
                        db.execute("DELETE FROM account_ids")
                    db.execute("CREATE TABLE identity_events (id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, actor_id INTEGER NOT NULL, action TEXT NOT NULL, account_id INTEGER, old_value TEXT, new_value TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(guild_id,user_id) REFERENCES players(guild_id,user_id) ON DELETE CASCADE)")
                    db.execute("PRAGMA user_version = 3")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def add_account(self, guild_id, user_id, name, primary=False, actor_id=None):
        display, key = riot_id(name)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO players VALUES (?, ?)", (guild_id, user_id))
                count = db.execute("SELECT count(*) FROM accounts WHERE guild_id=? AND user_id=? AND active=1", (guild_id, user_id)).fetchone()[0]
                primary = primary or count == 0
                previous_primary = db.execute("SELECT id FROM accounts WHERE guild_id=? AND user_id=? AND active=1 AND is_primary=1", (guild_id, user_id)).fetchone()
                if primary:
                    db.execute("UPDATE accounts SET is_primary=0 WHERE guild_id=? AND user_id=?", (guild_id, user_id))
                account_id = db.execute("INSERT INTO account_ids DEFAULT VALUES").lastrowid
                db.execute("DELETE FROM account_ids WHERE id=?", (account_id,))
                cursor = db.execute("INSERT INTO accounts(id,guild_id,user_id,riot_id,normalized,is_primary) VALUES (?,?,?,?,?,?)", (account_id, guild_id, user_id, display, key, int(primary)))
                db.execute("INSERT INTO account_names(account_id,name,normalized) VALUES (?,?,?)", (cursor.lastrowid, display, key))
                self._event(db, guild_id, user_id, "account_added", account_id, None, display, actor_id)
                if primary:
                    self._event(db, guild_id, user_id, "primary_changed", account_id, str(previous_primary[0]) if previous_primary else None, str(account_id), actor_id)
                db.execute("COMMIT")
                return cursor.lastrowid
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def rename_account(self, guild_id, user_id, account_id, name, actor_id=None):
        display, key = riot_id(name)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                previous = db.execute("SELECT riot_id FROM accounts WHERE id=? AND guild_id=? AND user_id=? AND active=1", (account_id, guild_id, user_id)).fetchone()
                if previous is None:
                    raise ValueError("Account not found")
                if previous[0] == display:
                    db.execute("COMMIT")
                    return
                cursor = db.execute("UPDATE accounts SET riot_id=?, normalized=? WHERE id=? AND guild_id=? AND user_id=? AND active=1", (display, key, account_id, guild_id, user_id))
                if cursor.rowcount != 1:
                    raise ValueError("Account not found")
                db.execute("INSERT INTO account_names(account_id,name,normalized) VALUES (?,?,?)", (account_id, display, key))
                self._event(db, guild_id, user_id, "account_renamed", account_id, previous[0], display, actor_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def add_alias(self, guild_id, user_id, name, actor_id=None):
        display, key = normalize_name(name)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO players VALUES (?, ?)", (guild_id, user_id))
                db.execute("INSERT INTO aliases(guild_id,user_id,name,normalized) VALUES (?,?,?,?)", (guild_id, user_id, display, key))
                self._event(db, guild_id, user_id, "alias_added", None, None, display, actor_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def list_profile(self, guild_id, user_id):
        with self.connect() as db:
            accounts = db.execute("SELECT id, riot_id, is_primary FROM accounts WHERE guild_id=? AND user_id=? AND active=1 ORDER BY is_primary DESC, id", (guild_id, user_id)).fetchall()
            aliases = db.execute("SELECT name FROM aliases WHERE guild_id=? AND user_id=? ORDER BY name", (guild_id, user_id)).fetchall()
            history = db.execute("SELECT a.id, n.name FROM accounts a JOIN account_names n ON n.account_id=a.id WHERE a.guild_id=? AND a.user_id=? ORDER BY a.id, n.id", (guild_id, user_id)).fetchall()
            return {"accounts": accounts, "aliases": [row[0] for row in aliases], "history": history}

    def list_events(self, guild_id, user_id):
        with self.connect() as db:
            return db.execute("SELECT actor_id, action, account_id, old_value, new_value, created_at FROM identity_events WHERE guild_id=? AND user_id=? ORDER BY id", (guild_id, user_id)).fetchall()

    def set_primary(self, guild_id, user_id, account_id, actor_id=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                found = db.execute("SELECT 1 FROM accounts WHERE id=? AND guild_id=? AND user_id=? AND active=1", (account_id, guild_id, user_id)).fetchone()
                if not found:
                    raise ValueError("Account not found")
                old = db.execute("SELECT id FROM accounts WHERE guild_id=? AND user_id=? AND active=1 AND is_primary=1", (guild_id, user_id)).fetchone()
                db.execute("UPDATE accounts SET is_primary=0 WHERE guild_id=? AND user_id=?", (guild_id, user_id))
                db.execute("UPDATE accounts SET is_primary=1 WHERE id=?", (account_id,))
                self._event(db, guild_id, user_id, "primary_changed", account_id, str(old[0]) if old else None, str(account_id), actor_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def retire_account(self, guild_id, user_id, account_id, actor_id=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute("SELECT riot_id, is_primary FROM accounts WHERE id=? AND guild_id=? AND user_id=? AND active=1", (account_id, guild_id, user_id)).fetchone()
                cursor = db.execute("UPDATE accounts SET active=0, is_primary=0 WHERE id=? AND guild_id=? AND user_id=? AND active=1", (account_id, guild_id, user_id))
                if cursor.rowcount != 1:
                    raise ValueError("Account not found")
                primary = db.execute("SELECT 1 FROM accounts WHERE guild_id=? AND user_id=? AND active=1 AND is_primary=1", (guild_id, user_id)).fetchone()
                if not primary:
                    db.execute("UPDATE accounts SET is_primary=1 WHERE id=(SELECT id FROM accounts WHERE guild_id=? AND user_id=? AND active=1 ORDER BY id LIMIT 1)", (guild_id, user_id))
                self._event(db, guild_id, user_id, "account_retired", account_id, old[0], None, actor_id)
                if old[1]:
                    replacement = db.execute("SELECT id FROM accounts WHERE guild_id=? AND user_id=? AND active=1 AND is_primary=1", (guild_id, user_id)).fetchone()
                    self._event(db, guild_id, user_id, "primary_changed", replacement[0] if replacement else None, str(account_id), str(replacement[0]) if replacement else None, actor_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def remove_alias(self, guild_id, user_id, name, actor_id=None):
        _, key = normalize_name(name)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute("SELECT name FROM aliases WHERE guild_id=? AND user_id=? AND normalized=?", (guild_id, user_id, key)).fetchone()
                if old is None:
                    raise ValueError("Alias not found")
                db.execute("DELETE FROM aliases WHERE guild_id=? AND user_id=? AND normalized=?", (guild_id, user_id, key))
                self._event(db, guild_id, user_id, "alias_removed", None, old[0], None, actor_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    @staticmethod
    def _event(db, guild_id, user_id, action, account_id, old, new, actor_id=None):
        db.execute("INSERT INTO identity_events(guild_id,user_id,actor_id,action,account_id,old_value,new_value) VALUES (?,?,?,?,?,?,?)", (guild_id, user_id, user_id if actor_id is None else actor_id, action, account_id, old, new))

    def delete_user(self, user_id):
        with self.connect() as db:
            db.execute("UPDATE identity_events SET actor_id=0 WHERE actor_id=? AND user_id<>?", (user_id, user_id))
            db.execute("DELETE FROM players WHERE user_id=?", (user_id,))

    def backup(self, destination):
        destination = Path(destination)
        if destination.resolve() == self.path.resolve():
            raise ValueError("Backup destination must be a new file")
        try:
            with destination.open("xb"):
                pass
        except FileExistsError as exc:
            raise ValueError("Backup destination must be a new file") from exc
        try:
            with self.connect() as source, closing(sqlite3.connect(str(destination))) as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup integrity check failed")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
