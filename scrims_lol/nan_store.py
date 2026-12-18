"""Durable, guild-scoped recognition jobs. This store does not call NaN."""

import hashlib
import json
import os
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


class NanStore:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def initialize(self):
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS nan_schema(version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM nan_schema").fetchone()
            if row and row[0] > 12:
                raise ValueError("Unsupported NaN schema")
            if not row:
                db.execute("CREATE TABLE nan_policy(id INTEGER PRIMARY KEY CHECK(id=1),owner_id INTEGER NOT NULL,models TEXT NOT NULL,allowed_until INTEGER NOT NULL DEFAULT 0,fallback_enabled INTEGER NOT NULL DEFAULT 0,fallback_daily_limit INTEGER NOT NULL DEFAULT 0)")
                db.execute("CREATE TABLE nan_config(guild_id INTEGER PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),scrims INTEGER NOT NULL DEFAULT 0 CHECK(scrims IN (0,1)),inhouses INTEGER NOT NULL DEFAULT 0 CHECK(inhouses IN (0,1)))")
                db.execute("CREATE TABLE nan_queues(guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),PRIMARY KEY(guild_id,queue_id))")
                db.execute("CREATE TABLE nan_jobs(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,actor_id INTEGER NOT NULL,image_hash TEXT NOT NULL,image BLOB NOT NULL,status TEXT NOT NULL CHECK(status IN ('pending','running','done','failed','privacy')),attempts INTEGER NOT NULL DEFAULT 0,next_attempt INTEGER NOT NULL DEFAULT 0,result_revision INTEGER NOT NULL,observations TEXT,result TEXT,created_at INTEGER NOT NULL,UNIQUE(guild_id,game_id,image_hash),FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
                db.execute("CREATE TABLE nan_paid_reservations(job_id INTEGER PRIMARY KEY REFERENCES nan_jobs(id),reserved_at INTEGER NOT NULL)")
                db.execute("INSERT INTO nan_schema VALUES(1)")
            if not row or row[0] == 1:
                db.execute("ALTER TABLE nan_policy ADD COLUMN primary_daily_limit INTEGER NOT NULL DEFAULT 0")
                db.execute("CREATE TABLE nan_primary_reservations(id INTEGER PRIMARY KEY AUTOINCREMENT,job_id INTEGER NOT NULL REFERENCES nan_jobs(id),reserved_at INTEGER NOT NULL,calls INTEGER NOT NULL CHECK(calls=3))")
                db.execute("UPDATE nan_schema SET version=2")
            if not row or row[0] <= 2:
                db.execute("ALTER TABLE nan_config ADD COLUMN auto_propose INTEGER NOT NULL DEFAULT 0 CHECK(auto_propose IN (0,1))")
                db.execute("UPDATE nan_schema SET version=3")
            if not row or row[0] <= 3:
                db.execute("ALTER TABLE nan_policy ADD COLUMN allow_other_models INTEGER NOT NULL DEFAULT 0 CHECK(allow_other_models IN (0,1))")
                db.execute("UPDATE nan_schema SET version=4")
            if not row or row[0] <= 4:
                db.execute("CREATE TABLE nan_policy_events(id INTEGER PRIMARY KEY AUTOINCREMENT,owner_id INTEGER NOT NULL,models TEXT NOT NULL,allowed_until INTEGER NOT NULL,primary_daily_limit INTEGER NOT NULL,fallback_daily_limit INTEGER NOT NULL,created_at INTEGER NOT NULL)")
                db.execute("UPDATE nan_schema SET version=5")
            if not row or row[0] <= 5:
                db.execute("CREATE TABLE nan_job_photos(job_id INTEGER NOT NULL REFERENCES nan_jobs(id),photo_id INTEGER NOT NULL REFERENCES match_photos(id),PRIMARY KEY(job_id,photo_id))")
                db.execute("UPDATE nan_schema SET version=6")
            if not row or row[0] <= 6:
                db.execute("ALTER TABLE nan_policy ADD COLUMN billing_authorized INTEGER NOT NULL DEFAULT 0 CHECK(billing_authorized IN (0,1))")
                db.execute("ALTER TABLE nan_policy_events ADD COLUMN billing_authorized INTEGER NOT NULL DEFAULT 0 CHECK(billing_authorized IN (0,1))")
                db.execute("UPDATE nan_schema SET version=7")
            if not row or row[0] <= 7:
                db.execute("CREATE TABLE nan_identity_rejections(guild_id INTEGER NOT NULL,job_id INTEGER NOT NULL REFERENCES nan_jobs(id),user_id INTEGER NOT NULL,name_key TEXT NOT NULL,created_at INTEGER NOT NULL,PRIMARY KEY(guild_id,job_id,user_id,name_key))")
                db.execute("UPDATE nan_schema SET version=8")
            if not row or row[0] <= 8:
                db.execute("ALTER TABLE nan_jobs ADD COLUMN error_code TEXT")
                db.execute("UPDATE nan_schema SET version=9")
            if not row or row[0] <= 9:
                db.execute("ALTER TABLE nan_jobs ADD COLUMN models_snapshot TEXT")
                db.execute("UPDATE nan_schema SET version=10")
            if not row or row[0] <= 10:
                db.execute("ALTER TABLE nan_jobs ADD COLUMN running_pid INTEGER")
                db.execute("CREATE TABLE nan_request_leases(token TEXT PRIMARY KEY,job_id INTEGER NOT NULL REFERENCES nan_jobs(id),process_id INTEGER NOT NULL,created_at INTEGER NOT NULL)")
                db.execute("UPDATE nan_schema SET version=11")
            if not row or row[0] <= 11:
                db.execute("CREATE TABLE IF NOT EXISTS nan_call_usage(token TEXT PRIMARY KEY,job_id INTEGER NOT NULL REFERENCES nan_jobs(id),model TEXT NOT NULL,started_at INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('unknown','reported')),prompt_tokens INTEGER,completion_tokens INTEGER,total_tokens INTEGER)")
                db.execute("CREATE TABLE IF NOT EXISTS nan_provider_usage(id INTEGER PRIMARY KEY AUTOINCREMENT,observed_at INTEGER NOT NULL,allowance REAL NOT NULL,used REAL NOT NULL,remaining REAL NOT NULL,pack_credits REAL NOT NULL)")
                db.execute("UPDATE nan_schema SET version=12")

    def configure_policy(self, owner_id, models, allowed_until, fallback_enabled=False, fallback_daily_limit=0, primary_daily_limit=0, allow_other_models=False, billing_authorized=False):
        if not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0 or not isinstance(models, (tuple, list)) or len(models) != 3 or any(not isinstance(m, str) or not m or len(m) > 100 for m in models) or len(set(models)) != 3:
            raise ValueError("Invalid owner policy")
        if "deepseek-v4-flash" in models:
            raise ValueError("The paid fallback cannot be a primary model")
        if set(models) != {"qwen4-35b-a3b", "gemma4", "qwen3.6"} and allow_other_models is not True:
            raise ValueError("Alternative models require explicit owner authorization")
        if not isinstance(allowed_until, int) or isinstance(allowed_until, bool) or allowed_until < 0 or not isinstance(fallback_daily_limit, int) or isinstance(fallback_daily_limit, bool) or not 0 <= fallback_daily_limit <= 100:
            raise ValueError("Invalid owner policy")
        if fallback_enabled and fallback_daily_limit == 0:
            raise ValueError("Fallback requires an explicit daily limit")
        if not isinstance(primary_daily_limit, int) or isinstance(primary_daily_limit, bool) or not 0 <= primary_daily_limit <= 3000:
            raise ValueError("Invalid primary daily limit")
        with self.transaction() as db:
            db.execute("INSERT INTO nan_policy(id,owner_id,models,allowed_until,fallback_enabled,fallback_daily_limit,primary_daily_limit,allow_other_models,billing_authorized) VALUES(1,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET owner_id=excluded.owner_id,models=excluded.models,allowed_until=excluded.allowed_until,fallback_enabled=excluded.fallback_enabled,fallback_daily_limit=excluded.fallback_daily_limit,primary_daily_limit=excluded.primary_daily_limit,allow_other_models=excluded.allow_other_models,billing_authorized=excluded.billing_authorized", (owner_id, json.dumps(models), allowed_until, int(bool(fallback_enabled)), fallback_daily_limit, primary_daily_limit, int(bool(allow_other_models)), int(billing_authorized is True)))
            db.execute("INSERT INTO nan_policy_events(owner_id,models,allowed_until,primary_daily_limit,fallback_daily_limit,created_at,billing_authorized) VALUES(?,?,?,?,?,?,?)", (owner_id, json.dumps(models), allowed_until, primary_daily_limit, fallback_daily_limit if fallback_enabled else 0, int(time.time()), int(billing_authorized is True)))

    def configure_guild(self, guild_id, enabled, scrims, inhouses, auto_propose=False, actor_id=None):
        if not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0:
            raise ValueError("Invalid guild")
        with self.transaction() as db:
            db.execute("INSERT INTO nan_config(guild_id,enabled,scrims,inhouses,auto_propose) VALUES(?,?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET enabled=excluded.enabled,scrims=excluded.scrims,inhouses=excluded.inhouses,auto_propose=excluded.auto_propose", (guild_id, int(bool(enabled)), int(bool(scrims)), int(bool(inhouses)), int(bool(auto_propose))))
            if actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,?,?,?)", (guild_id, actor_id, "nan_settings", json.dumps({"enabled": bool(enabled), "scrims": bool(scrims), "inhouses": bool(inhouses), "auto_propose": bool(auto_propose)}), int(time.time())))

    def guild_settings(self, guild_id):
        with self.transaction() as db:
            row = db.execute("SELECT enabled,scrims,inhouses,auto_propose FROM nan_config WHERE guild_id=?", (guild_id,)).fetchone()
            return dict(row) if row else None

    def owner_policy(self):
        with self.transaction() as db:
            row = db.execute("SELECT models,allowed_until,primary_daily_limit,fallback_daily_limit,allow_other_models,billing_authorized FROM nan_policy WHERE id=1").fetchone()
            if not row:
                return None
            data = dict(row)
            data["models"] = json.loads(data["models"])
            return data

    def policy_history(self, limit=20):
        with self.transaction() as db:
            rows = db.execute("SELECT id,owner_id,models,allowed_until,primary_daily_limit,fallback_daily_limit,billing_authorized,created_at FROM nan_policy_events ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 100)),)).fetchall()
            return [dict(row) for row in rows]

    def usage(self, now=None):
        now = int(time.time()) if now is None else int(now)
        start = now - now % 86400
        with self.transaction() as db:
            primary = db.execute("SELECT COALESCE(SUM(calls),0) FROM nan_primary_reservations WHERE reserved_at>=?", (start,)).fetchone()[0]
            fallback = db.execute("SELECT COUNT(*) FROM nan_paid_reservations WHERE reserved_at>=?", (start,)).fetchone()[0]
            observed = db.execute("SELECT j.observations FROM nan_jobs j WHERE j.observations IS NOT NULL AND (EXISTS(SELECT 1 FROM nan_primary_reservations p WHERE p.job_id=j.id AND p.reserved_at>=?) OR EXISTS(SELECT 1 FROM nan_paid_reservations f WHERE f.job_id=j.id AND f.reserved_at>=?))", (start, start)).fetchall()
            policy = db.execute("SELECT allowed_until,primary_daily_limit,fallback_daily_limit FROM nan_policy WHERE id=1").fetchone()
            ledger = db.execute("SELECT COUNT(*) AS calls,COALESCE(SUM(status='unknown'),0) AS unknown,COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,COALESCE(SUM(completion_tokens),0) AS completion_tokens,COALESCE(SUM(total_tokens),0) AS total_tokens FROM nan_call_usage WHERE started_at>=?", (start,)).fetchone()
        totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        for row in observed:
            observations = json.loads(row[0])
            for value in observations.values():
                usage = value.get("_usage", {}) if isinstance(value, dict) else {}
                for key in totals:
                    number = usage.get(key)
                    if isinstance(number, int) and not isinstance(number, bool) and 0 <= number <= 10000000:
                        totals[key] += number
        return {"primary_calls_reserved": primary, "fallback_calls_reserved": fallback, "tokens": totals, "call_ledger": dict(ledger), "policy": dict(policy) if policy else None}

    def begin_call(self, job_id, token, model, now=None):
        """Record an uncertain charge before sending; a crash never implies zero cost."""
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM nan_request_leases WHERE token=? AND job_id=? AND process_id=?", (token, job_id, os.getpid())).fetchone():
                return False
            db.execute("INSERT INTO nan_call_usage(token,job_id,model,started_at,status) VALUES(?,?,?,?,'unknown')", (token, job_id, model, now))
            return True

    def record_call_usage(self, token, usage):
        if not isinstance(usage, dict):
            return False
        values = [usage.get(key) for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')]
        if not any(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10000000 for v in values):
            return False
        values = [v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10000000 else None for v in values]
        with self.transaction() as db:
            return bool(db.execute("UPDATE nan_call_usage SET status='reported',prompt_tokens=?,completion_tokens=?,total_tokens=? WHERE token=? AND status='unknown'", (*values, token)).rowcount)

    def record_provider_usage(self, snapshot, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            db.execute("INSERT INTO nan_provider_usage(observed_at,allowance,used,remaining,pack_credits) VALUES(?,?,?,?,?)", (now, *(snapshot[key] for key in ('allowance', 'used', 'remaining', 'pack_credits'))))

    def configure_queue(self, guild_id, queue_id, enabled, actor_id=None):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM inhouse_queues WHERE guild_id=? AND id=?", (guild_id, queue_id)).fetchone():
                raise ValueError("Queue not found")
            db.execute("INSERT INTO nan_queues VALUES(?,?,?) ON CONFLICT(guild_id,queue_id) DO UPDATE SET enabled=excluded.enabled", (guild_id, queue_id, int(bool(enabled))))
            if actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,?,?,?)", (guild_id, actor_id, "nan_queue", json.dumps({"queue_id": queue_id, "enabled": bool(enabled)}), int(time.time())))

    def queue_enabled(self, guild_id, queue_id):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM inhouse_queues WHERE guild_id=? AND id=?", (guild_id, queue_id)).fetchone():
                raise ValueError("Queue not found")
            row = db.execute("SELECT enabled FROM nan_queues WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
            return bool(row and row[0])

    def enqueue(self, guild_id, game_id, actor_id, image, now=None, channel_id=None, message_id=None, url=None):
        if not isinstance(image, bytes) or not image or len(image) > 8 * 1024 * 1024:
            raise ValueError("Invalid image")
        if not (image.startswith(b"\x89PNG\r\n\x1a\n") or image.startswith(b"\xff\xd8\xff") or (len(image) >= 12 and image[:4] == b"RIFF" and image[8:12] == b"WEBP")):
            raise ValueError("Unsupported image")
        if any(value is not None for value in (channel_id, message_id, url)):
            if not isinstance(channel_id, int) or channel_id <= 0 or not isinstance(message_id, int) or message_id <= 0 or not isinstance(url, str):
                raise ValueError("Invalid screenshot source")
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname != "cdn.discordapp.com" or parsed.username or parsed.password or parsed.port not in (None, 443) or not parsed.path.startswith("/attachments/"):
                raise ValueError("Invalid screenshot source")
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            config = db.execute("SELECT * FROM nan_config WHERE guild_id=?", (guild_id,)).fetchone()
            if not game or game["is_test"] or game["status"] not in ("playing", "finished") or not config or not config["enabled"] or not config["scrims" if game["mode"] == "scrim" else "inhouses"]:
                raise ValueError("Recognition unavailable")
            allowed = db.execute("SELECT 1 FROM match_lineups WHERE game_id=? AND user_id=?", (game_id, actor_id)).fetchone()
            if not allowed and game["mode"] == "scrim" and game["encounter_id"]:
                allowed = db.execute("SELECT 1 FROM training_encounters WHERE guild_id=? AND id=? AND (captain_a=? OR captain_b=?)", (guild_id, game["encounter_id"], actor_id, actor_id)).fetchone()
            if not allowed:
                raise ValueError("Only participants can submit screenshots")
            if game["mode"] == "inhouse":
                queue = db.execute("SELECT q.enabled FROM inhouse_reservations r JOIN nan_queues q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=? AND r.match_id=? AND r.status='started'", (guild_id, game_id)).fetchone()
                if not queue or not queue[0]:
                    raise ValueError("Recognition unavailable")
            digest = hashlib.sha256(image).hexdigest()
            previous = db.execute("SELECT id FROM nan_jobs WHERE guild_id=? AND game_id=? AND image_hash=?", (guild_id, game_id, digest)).fetchone()
            if not previous:
                per_game = db.execute("SELECT COUNT(*) FROM nan_jobs WHERE guild_id=? AND game_id=? AND status!='privacy'", (guild_id, game_id)).fetchone()[0]
                pending = db.execute("SELECT COUNT(*) FROM nan_jobs WHERE guild_id=? AND status IN ('pending','running')", (guild_id,)).fetchone()[0]
                recent = db.execute("SELECT COUNT(*) FROM nan_jobs WHERE guild_id=? AND actor_id=? AND created_at>=?", (guild_id, actor_id, now - 3600)).fetchone()[0]
                if per_game >= 10 or pending >= 50 or recent >= 10:
                    raise ValueError("Screenshot processing limit reached")
            revision = db.execute("SELECT COALESCE(MAX(id),0) FROM match_results WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO nan_jobs(guild_id,game_id,actor_id,image_hash,image,status,result_revision,created_at) VALUES(?,?,?,?,?,'pending',?,?)", (guild_id, game_id, actor_id, digest, image, revision, now))
            job_id = db.execute("SELECT id FROM nan_jobs WHERE guild_id=? AND game_id=? AND image_hash=?", (guild_id, game_id, digest)).fetchone()[0]
            if url is not None:
                existing = db.execute("SELECT id FROM match_photos WHERE guild_id=? AND game_id=? AND channel_id=? AND message_id=? AND url=?", (guild_id, game_id, channel_id, message_id, url)).fetchone()
                photo_id = existing[0] if existing else db.execute("INSERT INTO match_photos(guild_id,game_id,actor_id,channel_id,message_id,url,created_at) VALUES(?,?,?,?,?,?,?)", (guild_id, game_id, actor_id, channel_id, message_id, url, now)).lastrowid
                if not existing or db.execute("SELECT 1 FROM nan_job_photos WHERE photo_id=?", (photo_id,)).fetchone():
                    db.execute("INSERT OR IGNORE INTO nan_job_photos VALUES(?,?)", (job_id, photo_id))
            return job_id

    def delete_user(self, user_id):
        with self.transaction() as db:
            # Images can contain every participant's name: redact the whole job.
            jobs = [row[0] for row in db.execute("SELECT id FROM nan_jobs WHERE actor_id=? OR game_id IN (SELECT l.game_id FROM match_lineups l JOIN match_games g ON g.id=l.game_id WHERE l.user_id=?)", (user_id, user_id)).fetchall()]
            for job_id in jobs:
                photos = [row[0] for row in db.execute("SELECT photo_id FROM nan_job_photos WHERE job_id=?", (job_id,)).fetchall()]
                db.execute("DELETE FROM nan_job_photos WHERE job_id=?", (job_id,))
                for photo_id in photos:
                    db.execute("DELETE FROM match_photos WHERE id=? AND NOT EXISTS(SELECT 1 FROM nan_job_photos WHERE photo_id=?)", (photo_id, photo_id))
            db.execute("UPDATE nan_jobs SET status='privacy',image_hash='redacted:' || id,image=X'',observations=NULL,result=NULL,actor_id=0,running_pid=NULL WHERE actor_id=? OR game_id IN (SELECT l.game_id FROM match_lineups l JOIN match_games g ON g.id=l.game_id WHERE l.user_id=?)", (user_id, user_id))
            db.execute("UPDATE nan_policy SET owner_id=0,allowed_until=0,fallback_enabled=0,primary_daily_limit=0,billing_authorized=0 WHERE owner_id=?", (user_id,))
            db.execute("UPDATE nan_policy_events SET owner_id=0 WHERE owner_id=?", (user_id,))
            db.execute("DELETE FROM nan_identity_rejections WHERE user_id=? OR job_id IN (SELECT id FROM nan_jobs WHERE status='privacy')", (user_id,))

    def claim(self, job_id, now=None):
        """Claim a job under the active owner and guild policies."""
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT j.*,p.models,p.allowed_until,p.fallback_enabled,p.fallback_daily_limit,p.primary_daily_limit,p.billing_authorized,g.mode,g.is_test,c.enabled,c.scrims,c.inhouses FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id JOIN nan_config c ON c.guild_id=j.guild_id JOIN nan_policy p ON p.id=1 WHERE j.id=? AND j.status='pending' AND j.next_attempt<=?", (job_id, now)).fetchone()
            if not row or row["is_test"] or not row["enabled"] or not row["billing_authorized"] or not row["scrims" if row["mode"] == "scrim" else "inhouses"] or row["allowed_until"] <= now:
                return None
            if row["mode"] == "inhouse" and not db.execute("SELECT 1 FROM inhouse_reservations r JOIN nan_queues q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=? AND r.match_id=? AND r.status='started' AND q.enabled=1", (row["guild_id"], row["game_id"])).fetchone():
                return None
            used = db.execute("SELECT COALESCE(SUM(calls),0) FROM nan_primary_reservations WHERE reserved_at>=?", (now - now % 86400,)).fetchone()[0]
            if used + 3 > row["primary_daily_limit"]:
                return None
            db.execute("INSERT INTO nan_primary_reservations(job_id,reserved_at,calls) VALUES(?,?,3)", (job_id, now))
            db.execute("UPDATE nan_jobs SET status='running',attempts=attempts+1,error_code=NULL,models_snapshot=?,running_pid=? WHERE id=? AND status='pending'", (row["models"], os.getpid(), job_id))
            result = dict(row)
            result["models"] = json.loads(result["models"])
            return result

    def reserve_fallback(self, job_id, now=None):
        """Reserve at most one paid request per job, before any HTTP call."""
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT p.allowed_until,p.fallback_enabled,p.fallback_daily_limit,p.billing_authorized FROM nan_policy p JOIN nan_jobs j ON j.id=? AND j.status='running' WHERE p.id=1", (job_id,)).fetchone()
            if not row or row["allowed_until"] <= now or not row["billing_authorized"] or not row["fallback_enabled"] or not row["fallback_daily_limit"]:
                return False
            if db.execute("SELECT 1 FROM nan_paid_reservations WHERE job_id=?", (job_id,)).fetchone():
                return False
            count = db.execute("SELECT COUNT(*) FROM nan_paid_reservations WHERE reserved_at>=?", (now - now % 86400,)).fetchone()[0]
            if count >= row["fallback_daily_limit"]:
                return False
            db.execute("INSERT INTO nan_paid_reservations VALUES(?,?)", (job_id, now))
            return True

    def still_authorized(self, job_id, models, now=None, paid=False):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT p.models,p.allowed_until,p.billing_authorized,p.primary_daily_limit,p.fallback_enabled,p.fallback_daily_limit,c.enabled,c.scrims,c.inhouses,g.mode,g.is_test,j.guild_id,j.game_id FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id JOIN nan_config c ON c.guild_id=j.guild_id JOIN nan_policy p ON p.id=1 WHERE j.id=? AND j.status='running'", (job_id,)).fetchone()
            if not row or row["is_test"] or not row["enabled"] or not row["billing_authorized"] or row["allowed_until"] <= now or json.loads(row["models"]) != list(models) or not row["scrims" if row["mode"] == "scrim" else "inhouses"]:
                return False
            used = db.execute("SELECT COALESCE(SUM(calls),0) FROM nan_primary_reservations WHERE reserved_at>=?", (now - now % 86400,)).fetchone()[0]
            reserved = db.execute("SELECT 1 FROM nan_primary_reservations WHERE job_id=? AND reserved_at>=? AND reserved_at<=?", (job_id, now - now % 86400, now)).fetchone()
            if not reserved or used > row["primary_daily_limit"]:
                return False
            if paid:
                fallback = db.execute("SELECT 1 FROM nan_paid_reservations WHERE job_id=? AND reserved_at>=? AND reserved_at<=?", (job_id, now - now % 86400, now)).fetchone()
                paid_count = db.execute("SELECT COUNT(*) FROM nan_paid_reservations WHERE reserved_at>=?", (now - now % 86400,)).fetchone()[0]
                if not fallback or not row["fallback_enabled"] or paid_count > row["fallback_daily_limit"]:
                    return False
            if row["mode"] == "inhouse":
                return bool(db.execute("SELECT 1 FROM inhouse_reservations r JOIN nan_queues q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=? AND r.match_id=? AND r.status='started' AND q.enabled=1", (row["guild_id"], row["game_id"])).fetchone())
            return True

    def fail(self, job_id, retryable=False, now=None, error_code="processing"):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT attempts FROM nan_jobs WHERE id=? AND status='running'", (job_id,)).fetchone()
            if not row:
                return False
            retry = bool(retryable and row["attempts"] < 3 and not db.execute("SELECT 1 FROM nan_paid_reservations WHERE job_id=?", (job_id,)).fetchone() and not db.execute("SELECT 1 FROM nan_call_usage WHERE job_id=? AND status='unknown'", (job_id,)).fetchone())
            safe_code = str(error_code) if isinstance(error_code, (int, str)) and str(error_code).replace("-", "").isalnum() and len(str(error_code)) <= 40 else "processing"
            db.execute("UPDATE nan_jobs SET status=?,next_attempt=?,error_code=?,running_pid=NULL WHERE id=? AND status='running'", ("pending" if retry else "failed", now + min(900, 30 * 2 ** row["attempts"]), safe_code, job_id))
            return True

    def recover_running(self):
        """Recover only jobs whose process has ended; never repeat paid calls."""
        with self.transaction() as db:
            pid = os.getpid()
            db.execute("DELETE FROM nan_request_leases WHERE process_id!=?", (pid,))
            db.execute("UPDATE nan_jobs SET status='failed',running_pid=NULL WHERE status='running' AND (running_pid IS NULL OR running_pid!=?) AND (running_pid IS NULL OR attempts>=3 OR EXISTS(SELECT 1 FROM nan_paid_reservations p WHERE p.job_id=nan_jobs.id) OR EXISTS(SELECT 1 FROM nan_call_usage u WHERE u.job_id=nan_jobs.id AND u.status='unknown'))", (pid,))
            db.execute("UPDATE nan_jobs SET status='pending',running_pid=NULL WHERE status='running' AND running_pid!=?", (pid,))

    def acquire_lease(self, job_id, token):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM nan_jobs WHERE id=? AND status='running' AND running_pid=?", (job_id, os.getpid())).fetchone():
                return False
            if db.execute("SELECT COUNT(*) FROM nan_request_leases").fetchone()[0] >= 3:
                return False
            db.execute("INSERT INTO nan_request_leases VALUES(?,?,?,?)", (token, job_id, os.getpid(), int(time.time())))
            return True

    def release_lease(self, token):
        with self.transaction() as db:
            db.execute("DELETE FROM nan_request_leases WHERE token=? AND process_id=?", (token, os.getpid()))

    def save_result(self, job_id, observations, result):
        encoded_obs = json.dumps(observations, ensure_ascii=False, separators=(",", ":"))
        encoded_result = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if len(encoded_obs) > 200000 or len(encoded_result) > 50000:
            raise ValueError("Recognition response too large")
        with self.transaction() as db:
            return bool(db.execute("UPDATE nan_jobs SET status='done',observations=?,result=?,image=X'',running_pid=NULL WHERE id=? AND status='running'", (encoded_obs, encoded_result, job_id)).rowcount)

    def result_for_participant(self, guild_id, job_id, user_id):
        with self.transaction() as db:
            row = db.execute("SELECT j.game_id,j.result_revision,j.result,j.observations,j.models_snapshot,g.blue_side,g.mode,g.status AS game_status,g.result_state,g.encounter_id,CASE WHEN g.mode='scrim' THEN e.thread_id ELSE r.lobby_thread_id END AS thread_id FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id LEFT JOIN training_encounters e ON e.guild_id=g.guild_id AND e.id=g.encounter_id LEFT JOIN inhouse_reservations r ON r.guild_id=g.guild_id AND r.match_id=g.id WHERE j.guild_id=? AND j.id=? AND j.status='done' AND EXISTS (SELECT 1 FROM match_lineups l WHERE l.game_id=j.game_id AND l.user_id=?)", (guild_id, job_id, user_id)).fetchone()
            if not row:
                raise ValueError("Recognition result unavailable")
            return {"game_id": row["game_id"], "revision": row["result_revision"], "blue_side": row["blue_side"], "mode": row["mode"], "game_status": row["game_status"], "result_state": row["result_state"], "encounter_id": row["encounter_id"], "thread_id": row["thread_id"], "result": json.loads(row["result"]), "observations": json.loads(row["observations"]) if row["observations"] else {}, "models": json.loads(row["models_snapshot"]) if row["models_snapshot"] else None}

    def job_status(self, guild_id, job_id, user_id):
        with self.transaction() as db:
            row = db.execute("SELECT j.id,j.game_id,j.status,j.attempts,j.next_attempt,j.error_code FROM nan_jobs j WHERE j.guild_id=? AND j.id=? AND j.status!='privacy' AND (j.actor_id=? OR EXISTS(SELECT 1 FROM match_lineups l WHERE l.game_id=j.game_id AND l.user_id=?))", (guild_id, job_id, user_id, user_id)).fetchone()
            if not row:
                raise ValueError("Recognition job unavailable")
            return dict(row)

    def recent_jobs(self, guild_id, limit=20):
        with self.transaction() as db:
            rows = db.execute("SELECT id,game_id,status,attempts,created_at FROM nan_jobs WHERE guild_id=? AND status!='privacy' ORDER BY id DESC LIMIT ?", (guild_id, max(1, min(int(limit), 100)))).fetchall()
            return [dict(row) for row in rows]

    def replace_result(self, guild_id, job_id, user_id, previous, updated):
        before = json.dumps(previous, ensure_ascii=False, separators=(",", ":"))
        after = json.dumps(updated, ensure_ascii=False, separators=(",", ":"))
        if len(after) > 50000:
            raise ValueError("Recognition response too large")
        with self.transaction() as db:
            return bool(db.execute("UPDATE nan_jobs SET result=? WHERE guild_id=? AND id=? AND status='done' AND result=? AND EXISTS(SELECT 1 FROM match_lineups l WHERE l.game_id=nan_jobs.game_id AND l.user_id=?)", (after, guild_id, job_id, before, user_id)).rowcount)

    def rejected_names(self, guild_id, job_id):
        with self.transaction() as db:
            return {(row[0], row[1]) for row in db.execute("SELECT user_id,name_key FROM nan_identity_rejections WHERE guild_id=? AND job_id=?", (guild_id, job_id)).fetchall()}

    def reject_candidates(self, guild_id, job_id, user_id):
        with self.transaction() as db:
            row = db.execute("SELECT j.result FROM nan_jobs j WHERE j.guild_id=? AND j.id=? AND j.status='done' AND EXISTS(SELECT 1 FROM match_lineups l WHERE l.game_id=j.game_id AND l.user_id=?)", (guild_id, job_id, user_id)).fetchone()
            if not row:
                raise ValueError("Recognition unavailable")
            result = json.loads(row[0])
            names = set()
            for player in result.get("players", []):
                identity = player.get("identity") if isinstance(player, dict) else None
                name = player.get("name") if isinstance(player, dict) else None
                if isinstance(identity, dict) and identity.get("candidate") == user_id and isinstance(name, str) and name.strip():
                    names.add(unicodedata.normalize("NFKC", name).strip().casefold())
            for name in names:
                db.execute("INSERT OR IGNORE INTO nan_identity_rejections VALUES(?,?,?,?,?)", (guild_id, job_id, user_id, name, int(time.time())))
            return len(names)

    def notification_context(self, job_id):
        with self.transaction() as db:
            row = db.execute("SELECT j.guild_id,j.game_id,j.actor_id,j.status,c.auto_propose,CASE WHEN g.mode='scrim' THEN e.thread_id ELSE r.lobby_thread_id END AS thread_id FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id JOIN nan_config c ON c.guild_id=j.guild_id LEFT JOIN training_encounters e ON e.guild_id=g.guild_id AND e.id=g.encounter_id LEFT JOIN inhouse_reservations r ON r.guild_id=g.guild_id AND r.match_id=g.id WHERE j.id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def auto_propose_allowed(self, job_id, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT j.guild_id,j.game_id,j.result,g.mode,g.is_test,c.enabled,c.scrims,c.inhouses,c.auto_propose,p.allowed_until,p.billing_authorized FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id JOIN nan_config c ON c.guild_id=j.guild_id JOIN nan_policy p ON p.id=1 WHERE j.id=? AND j.status='done'", (job_id,)).fetchone()
            if not row or row["is_test"] or not row["enabled"] or not row["billing_authorized"] or not row["auto_propose"] or row["allowed_until"] <= now or not row["scrims" if row["mode"] == "scrim" else "inhouses"]:
                return False
            if not row["result"] or json.loads(row["result"]).get("requires_manual_review"):
                return False
            if row["mode"] == "inhouse":
                return bool(db.execute("SELECT 1 FROM inhouse_reservations r JOIN nan_queues q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=? AND r.match_id=? AND r.status='started' AND q.enabled=1", (row["guild_id"], row["game_id"])).fetchone())
            return True

    def eligible_thread(self, guild_id, thread_id, user_id):
        """Find a current eligible match before downloading an attachment."""
        with self.transaction() as db:
            rows = db.execute("SELECT g.id,g.mode,g.encounter_id FROM match_games g LEFT JOIN training_encounters e ON e.guild_id=g.guild_id AND e.id=g.encounter_id LEFT JOIN inhouse_reservations r ON r.guild_id=g.guild_id AND r.match_id=g.id WHERE g.guild_id=? AND g.status IN ('playing','finished') AND g.is_test=0 AND (e.thread_id=? OR r.lobby_thread_id=?) ORDER BY g.id DESC", (guild_id, thread_id, thread_id)).fetchall()
            config = db.execute("SELECT * FROM nan_config WHERE guild_id=? AND enabled=1", (guild_id,)).fetchone()
            if not config:
                return None
            # A shared scrim thread can contain many games. Never fall back to
            # an older game merely because the sender was in its lineup.
            for game in rows[:1]:
                if not config["scrims" if game["mode"] == "scrim" else "inhouses"]:
                    continue
                if game["mode"] == "inhouse" and not db.execute("SELECT 1 FROM inhouse_reservations r JOIN nan_queues q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=? AND r.match_id=? AND r.status='started' AND q.enabled=1", (guild_id, game["id"])).fetchone():
                    continue
                participant = db.execute("SELECT 1 FROM match_lineups WHERE game_id=? AND user_id=?", (game["id"], user_id)).fetchone()
                if not participant and game["mode"] == "scrim":
                    participant = db.execute("SELECT 1 FROM training_encounters WHERE guild_id=? AND id=? AND (captain_a=? OR captain_b=?)", (guild_id, game["encounter_id"], user_id, user_id)).fetchone()
                if participant:
                    return game["id"]
            return None

    def pending(self, guild_ids, now=None, limit=30):
        if not guild_ids:
            return []
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            db.execute("DELETE FROM nan_request_leases WHERE process_id=? AND job_id IN (SELECT id FROM nan_jobs WHERE status IN ('pending','done','failed'))", (os.getpid(),))
            placeholders = ",".join("?" for _ in guild_ids)
            rows = db.execute("SELECT j.id FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id JOIN nan_config c ON c.guild_id=j.guild_id JOIN nan_policy p ON p.id=1 WHERE j.status='pending' AND j.next_attempt<=? AND p.allowed_until>? AND p.billing_authorized=1 AND g.is_test=0 AND c.enabled=1 AND ((g.mode='scrim' AND c.scrims=1) OR (g.mode='inhouse' AND c.inhouses=1 AND EXISTS(SELECT 1 FROM inhouse_reservations r JOIN nan_queues q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=g.guild_id AND r.match_id=g.id AND r.status='started' AND q.enabled=1))) AND j.guild_id IN (" + placeholders + ") ORDER BY j.next_attempt,j.id LIMIT ?", (now, now, *guild_ids, max(1, min(int(limit), 100)))).fetchall()
            return [row[0] for row in rows]

    def retry(self, guild_id, job_id, actor_id=None):
        with self.transaction() as db:
            changed = bool(db.execute("UPDATE nan_jobs SET status='pending',attempts=0,next_attempt=0,error_code=NULL WHERE guild_id=? AND id=? AND status='failed' AND length(image)>0", (guild_id, job_id)).rowcount)
            if changed and actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,?,?,?)", (guild_id, actor_id, "nan_retry", str(job_id), int(time.time())))
            return changed

    def identity_context(self, guild_id, game_id):
        with self.transaction() as db:
            game = db.execute("SELECT blue_side FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            if not game:
                raise ValueError("Match not found")
            result = []
            for slot in db.execute("SELECT side,lane,user_id FROM match_lineups WHERE game_id=? AND user_id IS NOT NULL", (game_id,)):
                user_id = slot["user_id"]
                names = [row[0] for row in db.execute("SELECT riot_id FROM accounts WHERE guild_id=? AND user_id=? AND active=1", (guild_id, user_id))]
                names.extend(row[0] for row in db.execute("SELECT n.name FROM account_names n JOIN accounts a ON a.id=n.account_id WHERE a.guild_id=? AND a.user_id=?", (guild_id, user_id)))
                normalized = [unicodedata.normalize("NFKC", name) for name in names]
                names.extend(name.rsplit("#", 1)[0].strip() for name in normalized if name.count("#") == 1 and name.rsplit("#", 1)[0].strip())
                names.extend(row[0] for row in db.execute("SELECT name FROM aliases WHERE guild_id=? AND user_id=?", (guild_id, user_id)))
                result.append({"user_id": user_id, "side": "blue" if slot["side"] == game["blue_side"] else "red", "position": slot["lane"], "names": names, "champions": []})
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='arencup_observations'").fetchone():
                observed = db.execute("SELECT payload FROM arencup_observations WHERE guild_id=? AND game_id=? AND draft_status IN ('completed','finalized')", (guild_id, game_id)).fetchone()
                if observed:
                    draft = json.loads(observed[0])
                    for color in ("blue", "red"):
                        lineup = draft.get("lineup", {}).get(color, [])
                        picks = draft.get("teams", {}).get(color, {}).get("picks", [])
                        for member in result:
                            if member["side"] != color:
                                continue
                            external = f"discord:{guild_id}:{member['user_id']}"
                            links = [p for p in lineup if p.get("externalPlayerId") == external]
                            if len(links) != 1:
                                continue
                            linked = links[0]
                            if isinstance(linked.get("name"), str):
                                member["names"].append(linked["name"])
                            position = linked.get("position")
                            if position not in ("top", "jungle", "mid", "adc", "support") or sum(p.get("position") == position for p in lineup) != 1:
                                continue
                            champions = [p.get("championName") or p.get("championKey") for p in picks if (p.get("finalPosition") or p.get("position")) == position]
                            if len(champions) == 1 and isinstance(champions[0], str):
                                member["champions"].append(champions[0])
            return result

    @staticmethod
    def _identity_candidates(db, guild_id, game_id, side, name):
        key = unicodedata.normalize("NFKC", name).strip().casefold()
        candidates = set()
        for member in db.execute("SELECT user_id FROM match_lineups WHERE game_id=? AND side=? AND user_id IS NOT NULL", (game_id, side)).fetchall():
            uid = member[0]
            names = [r[0] for r in db.execute("SELECT riot_id FROM accounts WHERE guild_id=? AND user_id=? AND active=1", (guild_id, uid))]
            names += [r[0] for r in db.execute("SELECT n.name FROM account_names n JOIN accounts a ON a.id=n.account_id WHERE a.guild_id=? AND a.user_id=?", (guild_id, uid))]
            normalized = [unicodedata.normalize("NFKC", name) for name in names]
            names += [name.rsplit("#", 1)[0].strip() for name in normalized if name.count("#") == 1 and name.rsplit("#", 1)[0].strip()]
            names += [r[0] for r in db.execute("SELECT name FROM aliases WHERE guild_id=? AND user_id=?", (guild_id, uid))]
            if any(unicodedata.normalize("NFKC", value).strip().casefold() == key for value in names):
                candidates.add(uid)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='arencup_observations'").fetchone():
            row = db.execute("SELECT o.payload,g.blue_side FROM arencup_observations o JOIN match_games g ON g.guild_id=o.guild_id AND g.id=o.game_id WHERE o.guild_id=? AND o.game_id=? AND o.draft_status IN ('completed','finalized')", (guild_id, game_id)).fetchone()
            if row:
                color = "blue" if side == row["blue_side"] else "red"
                lineup = json.loads(row["payload"]).get("lineup", {}).get(color, [])
                for entry in lineup:
                    draft_name, external = entry.get("name"), entry.get("externalPlayerId")
                    prefix = f"discord:{guild_id}:"
                    if not isinstance(draft_name, str) or unicodedata.normalize("NFKC", draft_name).strip().casefold() != key or not isinstance(external, str) or not external.startswith(prefix) or not external[len(prefix):].isascii() or not external[len(prefix):].isdigit():
                        continue
                    uid = int(external[len(prefix):])
                    if db.execute("SELECT 1 FROM match_lineups WHERE game_id=? AND side=? AND user_id=?", (game_id, side, uid)).fetchone():
                        candidates.add(uid)
        return candidates

    def apply_stats(self, guild_id, job_id, actor_id):
        """Apply unambiguous statistics without overwriting existing entries."""
        with self.transaction() as db:
            row = db.execute("SELECT j.game_id,j.result_revision,j.result,g.blue_side,g.status FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE j.guild_id=? AND j.id=? AND j.status='done' AND EXISTS (SELECT 1 FROM match_lineups l WHERE l.game_id=j.game_id AND l.user_id=?)", (guild_id, job_id, actor_id)).fetchone()
            if not row or row["status"] not in ("playing", "finished"):
                raise ValueError("Recognition unavailable")
            revision = db.execute("SELECT COALESCE(MAX(id),0) FROM match_results WHERE guild_id=? AND game_id=?", (guild_id, row["game_id"])).fetchone()[0]
            if revision != row["result_revision"]:
                events = db.execute("SELECT id,action,request_key,related_report_id FROM match_results WHERE guild_id=? AND game_id=? AND id>? ORDER BY id", (guild_id, row["game_id"], row["result_revision"])).fetchall()
                own_proposal = bool(events and events[0]["action"] == "report" and events[0]["request_key"] == f"nan:{job_id}")
                confirmed = len(events) == 1 or (len(events) == 2 and events[1]["action"] == "confirm" and events[1]["related_report_id"] == events[0]["id"])
                if not own_proposal or not confirmed:
                    raise ValueError("Match result changed while processing")
            recognized = json.loads(row["result"])
            duration = recognized.get("duration_seconds")
            if isinstance(duration, int) and not isinstance(duration, bool) and 60 <= duration <= 21600:
                db.execute("UPDATE match_games SET duration_seconds=? WHERE guild_id=? AND id=? AND duration_seconds IS NULL", (duration, guild_id, row["game_id"]))
            players = recognized.get("players", [])
            if not isinstance(players, list):
                raise ValueError("Invalid recognition")
            ids = [p.get("identity", {}).get("user_id") for p in players if isinstance(p, dict) and isinstance(p.get("identity"), dict)]
            counts = Counter(user_id for user_id in ids if isinstance(user_id, int) and not isinstance(user_id, bool))
            applied = 0
            for player in players:
                identity = player.get("identity") if isinstance(player, dict) else None
                if not isinstance(identity, dict):
                    continue
                user_id = identity.get("user_id")
                name = player.get("name")
                if not isinstance(user_id, int) or isinstance(user_id, bool) or counts[user_id] != 1:
                    continue
                side = row["blue_side"] if player.get("side") == "blue" else ("b" if row["blue_side"] == "a" else "a") if player.get("side") == "red" else None
                slot = db.execute("SELECT lane FROM match_lineups WHERE game_id=? AND side=? AND user_id=?", (row["game_id"], side, user_id)).fetchone()
                if not slot:
                    continue
                # Revalidate identity against all roster members on the same side.
                candidates = set()
                if isinstance(name, str) and name.strip():
                    candidates = self._identity_candidates(db, guild_id, row["game_id"], side, name)
                elif identity.get("reason") == "matched_registered_identity":
                    evidence = identity.get("evidence_names")
                    if isinstance(evidence, list) and 2 <= len(evidence) <= 3 and all(isinstance(item, str) and item.strip() for item in evidence) and all(self._identity_candidates(db, guild_id, row["game_id"], side, item) == {user_id} for item in evidence):
                        candidates.add(user_id)
                elif identity.get("reason") == "matched_draft_champion" and isinstance(player.get("champion"), str):
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='arencup_observations'").fetchone():
                        draft_row = db.execute("SELECT payload FROM arencup_observations WHERE guild_id=? AND game_id=? AND draft_status IN ('completed','finalized')", (guild_id, row["game_id"])).fetchone()
                        if draft_row:
                            draft = json.loads(draft_row[0])
                            color = player["side"]
                            lineup = draft.get("lineup", {}).get(color, [])
                            picks = draft.get("teams", {}).get(color, {}).get("picks", [])
                            champion_key = unicodedata.normalize("NFKC", player["champion"]).strip().casefold()
                            for member in db.execute("SELECT user_id FROM match_lineups WHERE game_id=? AND side=? AND user_id IS NOT NULL", (row["game_id"], side)).fetchall():
                                uid = member[0]
                                links = [p for p in lineup if p.get("externalPlayerId") == f"discord:{guild_id}:{uid}"]
                                if len(links) != 1:
                                    continue
                                position = links[0].get("position")
                                if position not in ("top", "jungle", "mid", "adc", "support") or sum(p.get("position") == position for p in lineup) != 1:
                                    continue
                                choices = [p.get("championName") or p.get("championKey") for p in picks if (p.get("finalPosition") or p.get("position")) == position]
                                if len(choices) == 1 and isinstance(choices[0], str) and unicodedata.normalize("NFKC", choices[0]).strip().casefold() == champion_key:
                                    candidates.add(uid)
                if candidates != {user_id}:
                    continue
                stats = {field: player[field] for field in ("kills", "deaths", "assists", "cs", "gold") if isinstance(player.get(field), int) and not isinstance(player[field], bool) and player[field] >= 0}
                if isinstance(player.get("champion"), str) and player["champion"]:
                    stats["champion"] = player["champion"]
                if not stats:
                    continue
                existing = db.execute("SELECT stats FROM match_stats WHERE game_id=? AND side=? AND lane=?", (row["game_id"], side, slot["lane"])).fetchone()
                if existing:
                    current = json.loads(existing[0])
                    if not isinstance(current, dict):
                        continue
                    missing = {key: value for key, value in stats.items() if key not in current or current[key] is None or (key == "champion" and current[key] == "")}
                    if missing:
                        current.update(missing)
                        db.execute("UPDATE match_stats SET stats=? WHERE game_id=? AND side=? AND lane=?", (json.dumps(current, ensure_ascii=False), row["game_id"], side, slot["lane"]))
                        applied += 1
                else:
                    db.execute("INSERT INTO match_stats(game_id,side,lane,stats) VALUES(?,?,?,?)", (row["game_id"], side, slot["lane"], json.dumps(stats, ensure_ascii=False)))
                    applied += 1
            return applied
