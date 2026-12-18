"""Server-scoped temporary participation suspensions and their audit trail."""

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


class ModerationStore:
    def __init__(self, path, cancel_reservation):
        self.path = Path(path)
        self.cancel_reservation = cancel_reservation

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
            db.execute("CREATE TABLE IF NOT EXISTS moderation_schema(version INTEGER NOT NULL)")
            version = db.execute("SELECT version FROM moderation_schema").fetchone()
            if version:
                if version[0] != 1:
                    raise ValueError("Unsupported moderation schema")
                return
            db.execute("CREATE TABLE moderation_suspensions(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER,actor_id INTEGER,reason TEXT NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,revoked_at INTEGER,revoked_by INTEGER,revocation_reason TEXT)")
            db.execute("CREATE INDEX moderation_active ON moderation_suspensions(guild_id,user_id,expires_at) WHERE revoked_at IS NULL")
            db.execute("CREATE TABLE moderation_actions(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,actor_id INTEGER,subject_id INTEGER,action TEXT NOT NULL,reason TEXT NOT NULL,created_at INTEGER NOT NULL,suspension_id INTEGER REFERENCES moderation_suspensions(id))")
            db.execute("INSERT INTO moderation_schema VALUES(1)")

    @staticmethod
    def blocked(db, guild_id, user_id, now=None):
        now = int(time.time()) if now is None else int(now)
        return bool(db.execute("SELECT 1 FROM moderation_suspensions WHERE guild_id=? AND user_id=? AND revoked_at IS NULL AND expires_at>? LIMIT 1", (guild_id, user_id, now)).fetchone())

    def is_blocked(self, guild_id, user_id):
        with self.transaction() as db:
            return self.blocked(db, guild_id, user_id)

    def any_blocked(self, guild_id, user_ids):
        with self.transaction() as db:
            return any(self.blocked(db, guild_id, user_id) for user_id in set(user_ids) if user_id)

    def suspend(self, guild_id, user_id, actor_id, reason, duration_seconds, now=None):
        now = int(time.time()) if now is None else int(now)
        reason = reason.strip()
        if not reason or len(reason) > 500 or not 1 <= int(duration_seconds) <= 365 * 86400:
            raise ValueError("Invalid suspension reason or duration")
        if not all(isinstance(value, int) and value > 0 for value in (guild_id, user_id, actor_id)):
            raise ValueError("Invalid suspension target")
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM moderation_suspensions WHERE guild_id=? AND user_id=? AND revoked_at IS NULL AND expires_at>?", (guild_id, user_id, now)).fetchone():
                raise ValueError("Player already has an active suspension")
            refs = [dict(r) for r in db.execute("SELECT r.* FROM inhouse_reservations r JOIN inhouse_reservation_players p ON p.guild_id=r.guild_id AND p.reservation_id=r.id WHERE r.guild_id=? AND r.status='ready' AND p.user_id=?", (guild_id, user_id))]
            for reservation in refs:
                db.execute("UPDATE inhouse_reservation_players SET confirmed=0 WHERE guild_id=? AND reservation_id=? AND user_id=?", (guild_id, reservation["id"], user_id))
                self.cancel_reservation(db, reservation)
            waiting = [dict(r) for r in db.execute("SELECT queue_id,duo_id FROM inhouse_entries WHERE guild_id=? AND user_id=?", (guild_id, user_id))]
            db.execute("DELETE FROM inhouse_entries WHERE guild_id=? AND user_id=?", (guild_id, user_id))
            db.execute("UPDATE inhouse_duo_invites SET status='expired' WHERE guild_id=? AND status='pending' AND (inviter=? OR invitee=?)", (guild_id, user_id, user_id))
            case_id = db.execute("INSERT INTO moderation_suspensions(guild_id,user_id,actor_id,reason,created_at,expires_at) VALUES(?,?,?,?,?,?)", (guild_id, user_id, actor_id, reason, now, now+int(duration_seconds))).lastrowid
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,subject_id,action,reason,created_at,suspension_id) VALUES(?,?,?,'suspend',?,?,?)", (guild_id, actor_id, user_id, reason, now, case_id))
            return {"id": case_id, "reservations": refs, "queues": waiting}

    def revoke(self, guild_id, case_id, actor_id, reason, now=None):
        now = int(time.time()) if now is None else int(now)
        reason = reason.strip()
        if not reason or len(reason) > 500:
            raise ValueError("A revocation reason is required")
        with self.transaction() as db:
            case = db.execute("SELECT * FROM moderation_suspensions WHERE guild_id=? AND id=? AND revoked_at IS NULL AND expires_at>?", (guild_id, case_id, now)).fetchone()
            if not case:
                raise ValueError("Active suspension not found")
            db.execute("UPDATE moderation_suspensions SET revoked_at=?,revoked_by=?,revocation_reason=? WHERE guild_id=? AND id=?", (now, actor_id, reason, guild_id, case_id))
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,subject_id,action,reason,created_at,suspension_id) VALUES(?,?,?,'revoke',?,?,?)", (guild_id, actor_id, case["user_id"], reason, now, case_id))

    def history(self, guild_id, limit=50):
        with self.transaction() as db:
            sql = "SELECT id,guild_id,actor_id,subject_id,action,reason,created_at,suspension_id FROM moderation_actions WHERE guild_id=? UNION ALL SELECT id,guild_id,actor_id,NULL AS subject_id,action,details AS reason,created_at,NULL AS suspension_id FROM match_admin_actions WHERE guild_id=? ORDER BY created_at DESC,id DESC LIMIT ?"
            return [dict(row) for row in db.execute(sql, (guild_id, guild_id, max(1, min(int(limit), 100))))]

    def record_action(self, guild_id, actor_id, action, reason, subject_id=None):
        if action not in ("recover_queue", "recover_ready", "recover_lobby", "refresh_rankings", "post_ranking", "team_delete_attempt", "team_audit_archive", "rating_verify", "rating_repair", "arencup_settings", "arencup_queue", "arencup_recover"):
            raise ValueError("Invalid recovery action")
        with self.transaction() as db:
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,subject_id,action,reason,created_at) VALUES(?,?,?,?,?,?)", (guild_id, actor_id, subject_id, action, str(reason)[:500], int(time.time())))

    def suspensions(self, guild_id, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM moderation_suspensions WHERE guild_id=? AND revoked_at IS NULL AND expires_at>? ORDER BY expires_at", (guild_id, now))]

    def cases(self, guild_id, limit=50):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM moderation_suspensions WHERE guild_id=? ORDER BY id DESC LIMIT ?", (guild_id, max(1, min(int(limit), 100))))]

    def get_case(self, guild_id, case_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM moderation_suspensions WHERE guild_id=? AND id=?", (guild_id, case_id)).fetchone()
            return dict(row) if row else None

    def delete_user(self, user_id):
        with self.transaction() as db:
            db.execute("UPDATE moderation_suspensions SET user_id=NULL,reason='',revocation_reason=NULL WHERE user_id=?", (user_id,))
            db.execute("UPDATE moderation_suspensions SET actor_id=NULL WHERE actor_id=?", (user_id,))
            db.execute("UPDATE moderation_suspensions SET revoked_by=NULL WHERE revoked_by=?", (user_id,))
            db.execute("UPDATE moderation_actions SET subject_id=NULL,reason='' WHERE subject_id=?", (user_id,))
            db.execute("UPDATE moderation_actions SET actor_id=NULL WHERE actor_id=?", (user_id,))
