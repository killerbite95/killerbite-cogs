"""Transactional, versioned transfer of the independent Inhouse records.

The destination must already have the matching schema initialized. External
NaN budget accounting is imported separately into the instance ledger; callers
must not start the recognition worker until both imports have succeeded.
"""

import sqlite3
import time
from contextlib import closing
from pathlib import Path


class MigrationError(RuntimeError):
    pass


# Queries are static and deliberately never select Scrim games or jobs.
_GAMES = "SELECT id FROM old.match_games WHERE mode='inhouse'"
_EVENTS = f"SELECT id FROM old.match_results WHERE game_id IN ({_GAMES})"
_JOBS = f"SELECT id FROM old.nan_jobs WHERE game_id IN ({_GAMES})"
_GUILDS = "SELECT guild_id FROM old.inhouse_queues UNION SELECT guild_id FROM old.match_games WHERE mode='inhouse'"
_TABLES = (
    ("players", f"guild_id IN ({_GUILDS})"),
    ("accounts", f"guild_id IN ({_GUILDS})"),
    ("account_names", f"account_id IN (SELECT id FROM old.accounts WHERE guild_id IN ({_GUILDS}))"),
    ("aliases", f"guild_id IN ({_GUILDS})"),
    ("identity_events", f"guild_id IN ({_GUILDS})"),
    ("moderation_suspensions", f"guild_id IN ({_GUILDS})"),
    ("moderation_actions", f"guild_id IN ({_GUILDS}) AND (suspension_id IS NOT NULL OR action LIKE 'inhouse_%' OR action LIKE 'queue_%')"),
    ("match_games", "mode='inhouse'"),
    ("match_lineups", f"game_id IN ({_GAMES})"),
    ("match_photos", f"game_id IN ({_GAMES})"),
    ("match_results", f"game_id IN ({_GAMES})"),
    ("match_stats", f"game_id IN ({_GAMES})"),
    ("match_admin_actions", f"game_id IN ({_GAMES})"),
    ("match_create_requests", f"game_id IN ({_GAMES})"),
    ("match_request_aliases", f"event_id IN ({_EVENTS})"),
    ("inhouse_queues", "1"),
    ("inhouse_entries", "1"),
    ("inhouse_duo_invites", "1"),
    ("inhouse_reservations", "1"),
    ("inhouse_reservation_players", "1"),
    ("inhouse_active_players", "1"),
    ("rating_rules", "1"),
    ("rating_queue_config", "1"),
    ("rating_players", "1"),
    ("rating_games", f"game_id IN ({_GAMES})"),
    ("rating_participants", f"game_id IN ({_GAMES})"),
    ("rating_movements", f"game_id IN ({_GAMES})"),
    ("rating_profiles", "1"),
    ("rating_revisions", "1"),
    ("rating_boards", "1"),
    ("rating_result_messages", f"game_id IN ({_GAMES})"),
    ("rating_movement_versions", f"game_id IN ({_GAMES})"),
    ("rating_checkpoints", f"game_id IN ({_GAMES})"),
    ("rating_dirty_messages", f"game_id IN ({_GAMES})"),
    ("arencup_authorizations", f"guild_id IN ({_GUILDS})"),
    ("arencup_config", f"guild_id IN ({_GUILDS})"),
    ("arencup_queue_config", "1"),
    ("arencup_jobs", f"game_id IN ({_GAMES})"),
    ("arencup_job_players", f"game_id IN ({_GAMES})"),
    ("arencup_observations", f"game_id IN ({_GAMES})"),
    ("nan_config", f"guild_id IN ({_GUILDS})"),
    ("nan_queues", "1"),
    ("nan_jobs", f"game_id IN ({_GAMES})"),
    ("nan_job_photos", f"job_id IN ({_JOBS})"),
    ("nan_identity_rejections", f"job_id IN ({_JOBS})"),
)


def migrate(source_path, destination_path, now=None, global_import_key=None):
    """Copy one complete snapshot once; never modify the source database."""
    source = Path(source_path).resolve(strict=True)
    destination = Path(destination_path).resolve(strict=True)
    if source == destination:
        raise MigrationError("Source and destination must be different files")
    now = int(time.time()) if now is None else int(now)
    with closing(sqlite3.connect(str(destination), timeout=10, isolation_level=None, uri=True)) as db:
        try:
            db.execute("ATTACH DATABASE ? AS old", (source.as_uri() + "?mode=ro",))
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS inhouses_import(version INTEGER PRIMARY KEY,completed_at INTEGER NOT NULL)")
            if db.execute("SELECT 1 FROM inhouses_import WHERE version=1").fetchone():
                db.execute("COMMIT")
                return False
            if db.execute("PRAGMA old.quick_check").fetchone()[0] != "ok":
                raise MigrationError("Source integrity check failed")
            violations = db.execute("PRAGMA old.foreign_key_check").fetchall()
            if any(row[0] not in ("nan_primary_reservations", "nan_paid_reservations") for row in violations):
                raise MigrationError("Source has invalid references")
            if db.execute("SELECT 1 FROM old.rating_games r JOIN old.match_games g ON g.id=r.game_id AND g.guild_id=r.guild_id WHERE g.mode!='inhouse' LIMIT 1").fetchone():
                raise MigrationError("Rating history contains a non-Inhouse game")
            if db.execute("SELECT 1 FROM old.inhouse_reservations r JOIN old.match_games g ON g.id=r.match_id AND g.guild_id=r.guild_id WHERE g.mode!='inhouse' LIMIT 1").fetchone():
                raise MigrationError("Inhouse reservation references a non-Inhouse game")
            if db.execute("SELECT 1 FROM old.nan_job_photos p JOIN old.nan_jobs j ON j.id=p.job_id JOIN old.match_photos f ON f.id=p.photo_id WHERE j.game_id != f.game_id OR j.guild_id != f.guild_id LIMIT 1").fetchone():
                raise MigrationError("Recognition image is linked to a different match")
            for table in ("rating_movements", "rating_movement_versions", "rating_checkpoints", "rating_result_messages", "rating_dirty_messages"):
                if db.execute(f"SELECT 1 FROM old.{table} r LEFT JOIN old.match_games g ON g.id=r.game_id AND g.guild_id=r.guild_id WHERE g.id IS NULL OR g.mode!='inhouse' LIMIT 1").fetchone():
                    raise MigrationError(f"Invalid rating history: {table}")
            for table, condition in _TABLES:
                old_columns = [row[1] for row in db.execute(f"PRAGMA old.table_info({table})")]
                columns = [row[1] for row in db.execute(f"PRAGMA main.table_info({table})")]
                if table in ("inhouse_queues", "inhouse_reservations"):
                    optional = {"deleted", "allow_duo", "allow_fill", "allow_secondary", "min_mmr", "max_mmr", "lobby_info", "suspended", "config_revision"}
                    columns = [column for column in columns if column not in optional or column in old_columns]
                excluded = {"arencup_config": {"scrims_enabled"}, "nan_config": {"scrims"}}.get(table, set())
                if not columns or columns != [c for c in old_columns if c not in excluded or c in columns]:
                    raise MigrationError(f"Schema mismatch: {table}")
                if db.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone():
                    raise MigrationError(f"Destination is not empty: {table}")
                selected = db.execute(f"SELECT COUNT(*) FROM old.{table} WHERE {condition}").fetchone()[0]
                projection = ",".join('"' + c.replace('"', '""') + '"' for c in columns)
                db.execute(f"INSERT INTO main.{table} ({projection}) SELECT {projection} FROM old.{table} WHERE {condition}")
                actual = db.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]
                if actual != selected:
                    raise MigrationError(f"Count mismatch: {table}")
                if "guild_id" in columns:
                    expected_groups = db.execute(f"SELECT guild_id,COUNT(*) FROM old.{table} WHERE {condition} GROUP BY guild_id ORDER BY guild_id").fetchall()
                    actual_groups = db.execute(f"SELECT guild_id,COUNT(*) FROM main.{table} GROUP BY guild_id ORDER BY guild_id").fetchall()
                    if expected_groups != actual_groups:
                        raise MigrationError(f"Server count mismatch: {table}")
            # Preserve high-water marks even when higher IDs belonged to Scrims or
            # were deleted. A future Inhouse must never reuse those identities.
            names = {table for table, _ in _TABLES} | {"account_ids"}
            for name in names:
                source_sequence = db.execute("SELECT seq FROM old.sqlite_sequence WHERE name=?", (name,)).fetchone()
                if source_sequence:
                    updated = db.execute("UPDATE main.sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (source_sequence[0], name))
                    if not updated.rowcount:
                        db.execute("INSERT INTO main.sqlite_sequence(name,seq) VALUES(?,?)", (name, source_sequence[0]))
            # A stopped source can leave an interrupted job marked running.
            # Its potentially charged calls remain in the global ledger.
            db.execute("UPDATE nan_jobs SET status='pending',running_pid=NULL WHERE status='running'")
            if db.execute("PRAGMA main.foreign_key_check").fetchone():
                raise MigrationError("Destination has invalid references")
            db.execute("INSERT INTO inhouses_import VALUES(1,?)", (now,))
            if global_import_key is not None:
                db.execute("CREATE TABLE IF NOT EXISTS inhouses_import_ledger(version INTEGER PRIMARY KEY,source_key TEXT NOT NULL)")
                db.execute("INSERT INTO inhouses_import_ledger VALUES(1,?)", (global_import_key,))
            db.execute("COMMIT")
            return True
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise


def imported_ledger_key(destination_path):
    with closing(sqlite3.connect(str(destination_path))) as db:
        present = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inhouses_import'").fetchone()
        if not present or not db.execute("SELECT 1 FROM inhouses_import WHERE version=1").fetchone():
            return None
        has_ledger = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inhouses_import_ledger'").fetchone()
        if not has_ledger:
            raise MigrationError("Migration marker has no global ledger reference")
        row = db.execute("SELECT source_key FROM inhouses_import_ledger WHERE version=1").fetchone()
        if not row:
            raise MigrationError("Global ledger reference is missing")
        return row[0]
