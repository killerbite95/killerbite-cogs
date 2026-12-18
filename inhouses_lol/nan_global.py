"""Instance-wide NaN policy and conservative, image-free usage ledger.

This module does not perform HTTP requests or store API credentials. Import is
read-only on the legacy SQLite database and transactional on the global ledger.
"""

import json
import hashlib
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


class GlobalLedgerError(RuntimeError):
    pass


class NanGlobalLedger:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(str(self.path), timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS global_schema(version INTEGER NOT NULL)")
            version = db.execute("SELECT version FROM global_schema").fetchall()
            if not version:
                db.execute("INSERT INTO global_schema VALUES(1)")
            elif len(version) != 1 or version[0][0] != 1:
                raise GlobalLedgerError("Unsupported global ledger version")
            db.execute("CREATE TABLE IF NOT EXISTS global_policy(id INTEGER PRIMARY KEY CHECK(id=1),owner_id INTEGER NOT NULL,models TEXT NOT NULL,allowed_until INTEGER NOT NULL,primary_daily_limit INTEGER NOT NULL,fallback_daily_limit INTEGER NOT NULL,fallback_enabled INTEGER NOT NULL,allow_other_models INTEGER NOT NULL,billing_authorized INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS global_reservations(source_key TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind IN ('primary','fallback')),category TEXT NOT NULL CHECK(category IN ('inhouse','scrim','ambiguous')),inhouse_job_id INTEGER,amount INTEGER NOT NULL CHECK(amount>0),reserved_at INTEGER NOT NULL,resolved_at INTEGER,created_at INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS global_calls(source_key TEXT PRIMARY KEY,category TEXT NOT NULL CHECK(category IN ('inhouse','scrim','ambiguous')),inhouse_job_id INTEGER,model TEXT NOT NULL,started_at INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('unknown','reported')),prompt_tokens INTEGER,completion_tokens INTEGER,total_tokens INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS global_imports(source_key TEXT PRIMARY KEY,version INTEGER NOT NULL,imported_at INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS global_audit(id INTEGER PRIMARY KEY AUTOINCREMENT,action TEXT NOT NULL,created_at INTEGER NOT NULL)")

    def import_legacy(self, source_path, source_key="scrims_lol", now=None):
        """Import policy and reservations exactly once; never copy Scrim jobs."""
        if not isinstance(source_key, str) or not source_key or len(source_key) > 80 or not source_key.isascii() or not all(c.isalnum() or c in "_-" for c in source_key):
            raise ValueError("Invalid source key")
        now = int(time.time()) if now is None else int(now)
        source = Path(source_path).resolve(strict=True)
        if source == self.path.resolve():
            raise GlobalLedgerError("Source and destination must be different files")
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as old:
            old.row_factory = sqlite3.Row
            old.execute("PRAGMA query_only=ON")
            old.execute("BEGIN")
            try:
                # Only IDs, aggregate counts and timestamps enter this snapshot.
                rows = old.execute("SELECT j.id,g.mode FROM nan_jobs j LEFT JOIN match_games g ON g.id=j.game_id AND g.guild_id=j.guild_id").fetchall()
                categories = {row["id"]: row["mode"] if row["mode"] in ("scrim", "inhouse") else "ambiguous" for row in rows}
                policy = old.execute("SELECT owner_id,models,allowed_until,primary_daily_limit,fallback_daily_limit,fallback_enabled,allow_other_models,billing_authorized FROM nan_policy WHERE id=1").fetchone()
                primary = old.execute("SELECT id,job_id,reserved_at,calls FROM nan_primary_reservations").fetchall()
                paid = old.execute("SELECT job_id,reserved_at FROM nan_paid_reservations").fetchall()
                calls = old.execute("SELECT token,job_id,model,started_at,status,prompt_tokens,completion_tokens,total_tokens FROM nan_call_usage").fetchall()
                with self.transaction() as db:
                    if db.execute("SELECT 1 FROM global_imports WHERE source_key=?", (source_key,)).fetchone():
                        return False
                    if db.execute("SELECT 1 FROM global_policy").fetchone():
                        raise GlobalLedgerError("Global policy already exists; resolve the conflict before import")
                    if policy:
                        models = json.loads(policy["models"])
                        if not isinstance(models, list) or len(models) != 3 or not all(isinstance(item, str) for item in models):
                            raise GlobalLedgerError("Invalid legacy policy")
                        db.execute("INSERT INTO global_policy VALUES(1,?,?,?,?,?,?,?,?)", tuple(policy))
                    for row in primary:
                        category = categories.get(row["job_id"], "ambiguous")
                        db.execute("INSERT INTO global_reservations VALUES(?,?,?,?,?,?,NULL,?)", (f"{source_key}:primary:{row['id']}", "primary", category, row["job_id"] if category == "inhouse" else None, row["calls"], row["reserved_at"], now))
                    for row in paid:
                        category = categories.get(row["job_id"], "ambiguous")
                        db.execute("INSERT INTO global_reservations VALUES(?,?,?,?,?,?,NULL,?)", (f"{source_key}:fallback:{row['job_id']}", "fallback", category, row["job_id"] if category == "inhouse" else None, 1, row["reserved_at"], now))
                    for row in calls:
                        category = categories.get(row["job_id"], "ambiguous")
                        # Do not retain the legacy lease identifier itself.
                        digest = hashlib.sha256(str(row["token"]).encode("utf-8")).hexdigest()
                        db.execute("INSERT INTO global_calls VALUES(?,?,?,?,?,?,?,?,?)", (f"{source_key}:call:{digest}", category, row["job_id"] if category == "inhouse" else None, row["model"], row["started_at"], row["status"], row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]))
                    db.execute("INSERT INTO global_imports VALUES(?,1,?)", (source_key, now))
                    db.execute("INSERT INTO global_audit(action,created_at) VALUES('legacy_import',?)", (now,))
                return True
            except (sqlite3.DatabaseError, KeyError, json.JSONDecodeError) as exc:
                raise GlobalLedgerError("Legacy NaN ledger is incompatible; no data was imported") from exc
            finally:
                old.execute("ROLLBACK")

    def daily_reservations(self, now=None):
        now = int(time.time()) if now is None else int(now)
        start = now - now % 86400
        with self.transaction() as db:
            rows = db.execute("SELECT kind,COALESCE(SUM(amount),0) AS total FROM global_reservations WHERE reserved_at>=? AND resolved_at IS NULL GROUP BY kind", (start,)).fetchall()
            totals = {"primary": 0, "fallback": 0}
            totals.update({row["kind"]: row["total"] for row in rows})
            return totals

    def has_import(self, source_key):
        with self.transaction() as db:
            return bool(db.execute("SELECT 1 FROM global_imports WHERE source_key=? AND version=1", (source_key,)).fetchone())

    def reserve(self, key, kind, category, job_id=None, now=None):
        """Reserve capacity atomically; repeating the same request is idempotent."""
        if not isinstance(key, str) or not key or len(key) > 160 or not key.isascii() or not all(c.isalnum() or c in "_:-" for c in key):
            raise ValueError("Invalid reservation key")
        if kind not in ("primary", "fallback") or category not in ("inhouse", "scrim", "ambiguous"):
            raise ValueError("Invalid reservation")
        if category == "inhouse":
            if not isinstance(job_id, int) or isinstance(job_id, bool) or job_id <= 0:
                raise ValueError("Invalid inhouse job")
        elif job_id is not None:
            raise ValueError("Only Inhouse reservations can retain job IDs")
        now = int(time.time()) if now is None else int(now)
        amount = 3 if kind == "primary" else 1
        with self.transaction() as db:
            previous = db.execute("SELECT kind,category,inhouse_job_id,amount,resolved_at FROM global_reservations WHERE source_key=?", (key,)).fetchone()
            if previous:
                if (previous["kind"], previous["category"], previous["inhouse_job_id"], previous["amount"]) != (kind, category, job_id, amount):
                    raise GlobalLedgerError("Reservation key already used")
                return previous["resolved_at"] is None
            policy = db.execute("SELECT * FROM global_policy WHERE id=1").fetchone()
            if not policy or not policy["billing_authorized"] or policy["allowed_until"] <= now:
                return False
            if kind == "fallback" and not policy["fallback_enabled"]:
                return False
            limit = policy["primary_daily_limit"] if kind == "primary" else policy["fallback_daily_limit"]
            used = db.execute("SELECT COALESCE(SUM(amount),0) FROM global_reservations WHERE kind=? AND reserved_at>=? AND resolved_at IS NULL", (kind, now - now % 86400)).fetchone()[0]
            if used + amount > limit:
                return False
            db.execute("INSERT INTO global_reservations VALUES(?,?,?,?,?,?,NULL,?)", (key, kind, category, job_id, amount, now, now))
            return True

    def resolve(self, key, owner_id, now=None):
        """Allow only the configured owner to explicitly release a reservation."""
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            policy = db.execute("SELECT owner_id FROM global_policy WHERE id=1").fetchone()
            if not policy or policy["owner_id"] != owner_id:
                raise PermissionError("Only the policy owner may resolve a reservation")
            changed = db.execute("UPDATE global_reservations SET resolved_at=? WHERE source_key=? AND resolved_at IS NULL", (now, key)).rowcount
            if changed:
                db.execute("INSERT INTO global_audit(action,created_at) VALUES('reservation_resolved',?)", (now,))
            return bool(changed)
