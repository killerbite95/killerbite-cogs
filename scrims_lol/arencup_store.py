"""Local draft creation ledger. Credentials and private role links are never stored."""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


class ArenCupStore:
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
            db.execute("CREATE TABLE IF NOT EXISTS arencup_schema(version INTEGER NOT NULL)")
            version = db.execute("SELECT version FROM arencup_schema").fetchone()
            if version and version[0] > 10:
                raise ValueError("Unsupported ArenCup schema")
            if not version:
                db.execute("CREATE TABLE arencup_config(guild_id INTEGER PRIMARY KEY,organization_id TEXT NOT NULL,config_id TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)))")
                db.execute("CREATE TABLE arencup_queue_config(guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),PRIMARY KEY(guild_id,queue_id))")
                db.execute("CREATE TABLE arencup_jobs(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,organization_id TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('pending','created','privacy')),series_id TEXT,draft_id TEXT,created_at INTEGER NOT NULL,queue_id INTEGER,PRIMARY KEY(guild_id,game_id),FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
                db.execute("CREATE TABLE arencup_job_players(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,user_id INTEGER NOT NULL,PRIMARY KEY(guild_id,game_id,user_id),FOREIGN KEY(guild_id,game_id) REFERENCES arencup_jobs(guild_id,game_id))")
                db.execute("INSERT INTO arencup_schema VALUES(1)")
            if not version or version[0] == 1:
                db.execute("CREATE TABLE arencup_authorizations(guild_id INTEGER PRIMARY KEY,organization_id TEXT NOT NULL,owner_id INTEGER NOT NULL,authorized_at INTEGER NOT NULL)")
                db.execute("UPDATE arencup_config SET enabled=0")
                db.execute("UPDATE arencup_schema SET version=2")
            if not version or version[0] <= 2:
                db.execute("ALTER TABLE arencup_config ADD COLUMN scrims_enabled INTEGER NOT NULL DEFAULT 0 CHECK(scrims_enabled IN (0,1))")
                db.execute("ALTER TABLE arencup_config ADD COLUMN inhouse_enabled INTEGER NOT NULL DEFAULT 0 CHECK(inhouse_enabled IN (0,1))")
                db.execute("UPDATE arencup_schema SET version=3")
            if not version or version[0] <= 3:
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN captain_a INTEGER")
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN captain_b INTEGER")
                db.execute("UPDATE arencup_schema SET version=4")
            if not version or version[0] <= 4:
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN next_attempt INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN draft_status TEXT")
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN draft_revision INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE arencup_schema SET version=5")
            if not version or version[0] <= 5:
                db.execute("CREATE TABLE arencup_observations(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,draft_status TEXT NOT NULL,payload TEXT NOT NULL,updated_at INTEGER NOT NULL,PRIMARY KEY(guild_id,game_id),FOREIGN KEY(guild_id,game_id) REFERENCES arencup_jobs(guild_id,game_id))")
                db.execute("UPDATE arencup_schema SET version=6")
            if not version or version[0] <= 6:
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN delivered_a INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN delivered_b INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN delivered_spectator INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE arencup_schema SET version=7")
            if not version or version[0] <= 7:
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1))")
                db.execute("UPDATE arencup_schema SET version=8")
            if not version or version[0] <= 8:
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN creation_attempted INTEGER NOT NULL DEFAULT 0 CHECK(creation_attempted IN (0,1))")
                db.execute("UPDATE arencup_schema SET version=9")
            if not version or version[0] <= 9:
                db.execute("ALTER TABLE arencup_jobs ADD COLUMN last_synced_revision INTEGER NOT NULL DEFAULT -1")
                db.execute("UPDATE arencup_schema SET version=10")

    def authorize_organization(self, guild_id, organization_id, owner_id):
        if not isinstance(guild_id, int) or guild_id <= 0 or not isinstance(owner_id, int) or owner_id <= 0 or isinstance(organization_id, bool) or not isinstance(organization_id, (int, str)) or not str(organization_id).strip() or len(str(organization_id)) > 100:
            raise ValueError("Invalid organization assignment")
        organization_id = str(organization_id).strip()
        with self.transaction() as db:
            previous = db.execute("SELECT organization_id FROM arencup_authorizations WHERE guild_id=?", (guild_id,)).fetchone()
            if previous and previous[0] != organization_id:
                db.execute("UPDATE arencup_config SET enabled=0 WHERE guild_id=?", (guild_id,))
            db.execute("INSERT INTO arencup_authorizations VALUES(?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET organization_id=excluded.organization_id,owner_id=excluded.owner_id,authorized_at=excluded.authorized_at", (guild_id, organization_id, owner_id, int(time.time())))

    def authorization(self, guild_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM arencup_authorizations WHERE guild_id=?", (guild_id,)).fetchone()
            return dict(row) if row else None

    def configure(self, guild_id, organization_id, config_id, enabled=False, *, scope_verified=False):
        if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0 or
                isinstance(organization_id, bool) or not isinstance(organization_id, (int, str)) or
                not str(organization_id).strip() or len(str(organization_id)) > 100 or
                not isinstance(config_id, str) or not config_id.strip() or len(config_id) > 100):
            raise ValueError("Organization and config are required")
        if enabled and scope_verified is not True:
            raise ValueError("Organization scope must be verified before enabling")
        with self.transaction() as db:
            allowed = db.execute("SELECT organization_id FROM arencup_authorizations WHERE guild_id=?", (guild_id,)).fetchone()
            if not allowed or allowed[0] != str(organization_id).strip():
                raise ValueError("Organization is not authorized for this server")
            db.execute("INSERT INTO arencup_config(guild_id,organization_id,config_id,enabled) VALUES(?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET organization_id=excluded.organization_id,config_id=excluded.config_id,enabled=excluded.enabled", (guild_id, str(organization_id), str(config_id), int(bool(enabled))))

    def set_mode_enabled(self, guild_id, mode, enabled):
        column = {"scrim": "scrims_enabled", "inhouse": "inhouse_enabled"}.get(mode)
        if not column:
            raise ValueError("Invalid draft mode")
        with self.transaction() as db:
            if not db.execute("UPDATE arencup_config SET " + column + "=? WHERE guild_id=?", (int(bool(enabled)), guild_id)).rowcount:
                raise ValueError("Draft integration is not configured")

    def set_queue_enabled(self, guild_id, queue_id, enabled):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM inhouse_queues WHERE guild_id=? AND id=?", (guild_id, queue_id)).fetchone():
                raise ValueError("Queue not found")
            db.execute("INSERT INTO arencup_queue_config VALUES(?,?,?) ON CONFLICT(guild_id,queue_id) DO UPDATE SET enabled=excluded.enabled", (guild_id, queue_id, int(bool(enabled))))

    def queue_enabled(self, guild_id, queue_id):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM inhouse_queues WHERE guild_id=? AND id=?", (guild_id, queue_id)).fetchone():
                raise ValueError("Queue not found")
            row = db.execute("SELECT enabled FROM arencup_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
            return bool(row and row[0])

    def settings(self, guild_id, queue_id=None, mode=None):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM arencup_config WHERE guild_id=?", (guild_id,)).fetchone()
            if not row:
                return None
            settings = dict(row)
            allowed = db.execute("SELECT organization_id FROM arencup_authorizations WHERE guild_id=?", (guild_id,)).fetchone()
            if not allowed or allowed[0] != settings["organization_id"]:
                settings["enabled"] = 0
            if mode:
                column = {"scrim": "scrims_enabled", "inhouse": "inhouse_enabled"}.get(mode)
                if not column:
                    raise ValueError("Invalid draft mode")
                settings["enabled"] = int(bool(settings["enabled"]) and bool(settings[column]))
            if queue_id is not None:
                override = db.execute("SELECT enabled FROM arencup_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
                settings["enabled"] = int(bool(settings["enabled"]) and bool(override and override[0]))
            return settings

    def prepare(self, guild_id, game_id, payload, user_ids, queue_id=None, now=None, captain_a=None, captain_b=None):
        now = int(time.time()) if now is None else int(now)
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.transaction() as db:
            config = db.execute("SELECT * FROM arencup_config WHERE guild_id=?", (guild_id,)).fetchone()
            if not config or not config["enabled"]:
                return False
            allowed = db.execute("SELECT organization_id FROM arencup_authorizations WHERE guild_id=?", (guild_id,)).fetchone()
            if not allowed or allowed[0] != config["organization_id"]:
                return False
            if str(payload.get("organizationId")) != config["organization_id"]:
                raise ValueError("Organization mismatch")
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=? AND status='playing'", (guild_id, game_id)).fetchone()
            if not game:
                raise ValueError("Match not available")
            if game["is_test"]:
                return False
            if not config["scrims_enabled" if game["mode"] == "scrim" else "inhouse_enabled"]:
                return False
            if game["mode"] == "inhouse":
                reservation = db.execute("SELECT queue_id FROM inhouse_reservations WHERE guild_id=? AND match_id=? AND status='started'", (guild_id, game_id)).fetchone()
                if not reservation or (queue_id is not None and queue_id != reservation[0]):
                    raise ValueError("Inhouse queue does not match the game")
                queue_id = reservation[0]
                queue = db.execute("SELECT enabled FROM arencup_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
                if not queue or not queue[0]:
                    return False
            elif queue_id is not None:
                raise ValueError("A scrim cannot use an inhouse queue")
            expected = {(row["side"], row["lane"], row["user_id"]) for row in db.execute("SELECT side,lane,user_id FROM match_lineups WHERE game_id=?", (game_id,))}
            if len(expected) != 10 or any(item[2] is None for item in expected):
                raise ValueError("Match lineup is incomplete")
            if payload.get("bestOf") != 1 or payload.get("creationMode") != "all" or payload.get("draftMode") != "classic" or payload.get("configId") != config["config_id"] or payload.get("externalSeriesId") != f"discord:{guild_id}:game:{game_id}" or payload.get("externalTournamentId") != f"discord:{guild_id}":
                raise ValueError("Invalid draft snapshot")
            submitted = set()
            team_ids = set()
            for colour in ("blue", "red"):
                side = game["blue_side"] if colour == "blue" else ("b" if game["blue_side"] == "a" else "a")
                team = payload.get(colour + "Team")
                if not isinstance(team, dict) or not isinstance(team.get("players"), list) or len(team["players"]) != 5:
                    raise ValueError("Invalid draft lineup")
                team_id = team.get("externalTeamId")
                if not isinstance(team_id, str) or not team_id or team_id in team_ids:
                    raise ValueError("Invalid draft team")
                team_ids.add(team_id)
                for player in team["players"]:
                    if not isinstance(player, dict):
                        raise ValueError("Invalid draft lineup")
                    prefix = f"discord:{guild_id}:"
                    external = player.get("externalPlayerId", "")
                    if not isinstance(external, str) or not external.startswith(prefix) or not external[len(prefix):].isascii() or not external[len(prefix):].isdigit():
                        raise ValueError("Invalid player identity")
                    submitted.add((side, player.get("position"), int(external[len(prefix):])))
            if len(submitted) != 10 or submitted != expected or set(user_ids) != {item[2] for item in expected}:
                raise ValueError("Draft lineup does not match the confirmed match")
            previous = db.execute("SELECT payload,state FROM arencup_jobs WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            if previous:
                if previous["state"] == "privacy" or previous["payload"] != canonical:
                    raise ValueError("Draft job already has another snapshot")
                return True
            db.execute("INSERT INTO arencup_jobs(guild_id,game_id,organization_id,payload,state,created_at,queue_id,captain_a,captain_b) VALUES(?,?,?,?,'pending',?,?,?,?)", (guild_id, game_id, config["organization_id"], canonical, now, queue_id, captain_a, captain_b))
            tracked = set(user_ids) | {uid for uid in (captain_a, captain_b) if uid is not None}
            db.executemany("INSERT INTO arencup_job_players VALUES(?,?,?)", ((guild_id, game_id, uid) for uid in tracked))
            return True

    def get(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM arencup_jobs WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            return dict(row) if row else None

    def capture_match(self, guild_id, game_id, builder):
        """Capture a confirmed lineup without depending on Discord availability."""
        with self.transaction() as db:
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=? AND status='playing'", (guild_id, game_id)).fetchone()
            config = db.execute("SELECT * FROM arencup_config WHERE guild_id=? AND enabled=1", (guild_id,)).fetchone()
            allowed = db.execute("SELECT organization_id FROM arencup_authorizations WHERE guild_id=?", (guild_id,)).fetchone()
            if not game or game["is_test"] or not config or not allowed or allowed[0] != config["organization_id"]:
                return False
            if not config["scrims_enabled" if game["mode"] == "scrim" else "inhouse_enabled"]:
                return False
            queue_id = None
            encounter = None
            if game["mode"] == "inhouse":
                reservation = db.execute("SELECT queue_id FROM inhouse_reservations WHERE guild_id=? AND match_id=? AND status='started'", (guild_id, game_id)).fetchone()
                if not reservation:
                    return False
                queue_id = reservation[0]
                enabled = db.execute("SELECT enabled FROM arencup_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
                if not enabled or not enabled[0]:
                    return False
            else:
                encounter = db.execute("SELECT * FROM training_encounters WHERE guild_id=? AND id=?", (guild_id, game["encounter_id"])).fetchone()
                if not encounter or not encounter["captain_a"] or not encounter["captain_b"]:
                    return False
            rows = db.execute("SELECT l.side,l.lane,l.user_id,(SELECT a.riot_id FROM accounts a WHERE a.guild_id=? AND a.user_id=l.user_id AND a.active=1 AND a.is_primary=1 LIMIT 1) AS riot_id FROM match_lineups l WHERE l.game_id=? ORDER BY l.side,l.lane", (guild_id, game_id)).fetchall()
            if len(rows) != 10 or any(row["user_id"] is None for row in rows):
                return False
            names, captain = {}, {}
            for side in ("a", "b"):
                members = [r for r in rows if r["side"] == side]
                if len(members) != 5:
                    return False
                if encounter:
                    captain[side] = encounter["captain_" + side]
                    team_id = encounter["team_" + side + "_id"]
                    name = encounter["team_" + side + "_name"] or f"Team {side.upper()}"
                    external = f"discord:{guild_id}:team:{team_id}" if team_id else f"discord:{guild_id}:encounter:{encounter['id']}:side:{side}"
                else:
                    # Inhouses have no captains; assign each TOP player for the draft.
                    captain[side] = next((r["user_id"] for r in members if r["lane"] == "top"), None)
                    name, external = f"Team {side.upper()}", f"discord:{guild_id}:game:{game_id}:side:{side}"
                names[side] = {"externalTeamId": external, "name": name, "players": [{"discord_id": r["user_id"], "name": r["riot_id"] or f"Discord-{r['user_id']}", "position": r["lane"]} for r in members]}
            if not captain["a"] or not captain["b"] or captain["a"] == captain["b"]:
                return False
            blue = game["blue_side"]
            red = "b" if blue == "a" else "a"
            payload = builder(guild_id, game_id, config["organization_id"], config["config_id"], names[blue], names[red])
            users = [r["user_id"] for r in rows]
        return self.prepare(guild_id, game_id, payload, users, queue_id, captain_a=captain["a"], captain_b=captain["b"])

    def work_items(self, limit=50, now=None, guild_ids=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            if guild_ids is not None and not guild_ids:
                return []
            clause = " AND j.guild_id IN (" + ",".join("?" for _ in guild_ids) + ")" if guild_ids is not None else ""
            rows = db.execute("SELECT j.guild_id,j.game_id,j.state FROM arencup_jobs j JOIN arencup_config c ON c.guild_id=j.guild_id JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE j.state IN ('pending','created') AND j.cancelled=0 AND g.is_test=0 AND c.enabled=1 AND (j.next_attempt<=? OR (j.next_attempt=9223372036854775807 AND j.last_synced_revision != (SELECT COALESCE(MAX(id),0) FROM match_results r WHERE r.guild_id=j.guild_id AND r.game_id=j.game_id))) AND ((j.queue_id IS NULL AND c.scrims_enabled=1) OR (j.queue_id IS NOT NULL AND c.inhouse_enabled=1 AND EXISTS(SELECT 1 FROM arencup_queue_config q WHERE q.guild_id=j.guild_id AND q.queue_id=j.queue_id AND q.enabled=1)))" + clause + " ORDER BY j.next_attempt,j.created_at,j.game_id LIMIT ?", (now, *(guild_ids or ()), max(1, min(int(limit), 200)))).fetchall()
            return [dict(row) for row in rows]

    def schedule(self, guild_id, game_id, success, now=None, revision=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT attempts FROM arencup_jobs WHERE guild_id=? AND game_id=? AND state IN ('pending','created')", (guild_id, game_id)).fetchone()
            if row:
                if success and revision is not None:
                    done = db.execute("SELECT 1 FROM arencup_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE j.guild_id=? AND j.game_id=? AND j.draft_status IN ('completed','finalized') AND (g.status='void' OR (g.status='finished' AND g.result_state='confirmed')) AND ?=(SELECT COALESCE(MAX(id),0) FROM match_results r WHERE r.guild_id=g.guild_id AND r.game_id=g.id)", (guild_id, game_id, revision)).fetchone()
                    if done:
                        db.execute("UPDATE arencup_jobs SET attempts=0,next_attempt=9223372036854775807,last_synced_revision=? WHERE guild_id=? AND game_id=?", (revision, guild_id, game_id))
                        return
                attempts = 0 if success else min(10, row[0] + 1)
                delay = 60 if success else min(3600, 15 * (2 ** min(attempts, 8)))
                db.execute("UPDATE arencup_jobs SET attempts=?,next_attempt=? WHERE guild_id=? AND game_id=?", (attempts, now + delay, guild_id, game_id))

    def mark_delivered(self, guild_id, game_id, role):
        column = {"a": "delivered_a", "b": "delivered_b", "spectator": "delivered_spectator"}.get(role)
        if not column:
            raise ValueError("Invalid draft role")
        with self.transaction() as db:
            if not db.execute("UPDATE arencup_jobs SET " + column + "=1 WHERE guild_id=? AND game_id=? AND state='created'", (guild_id, game_id)).rowcount:
                raise ValueError("Draft job unavailable")

    def public_channel(self, guild_id, game_id):
        """Return the configured publication channel, never a private role link."""
        with self.transaction() as db:
            row = db.execute("SELECT CASE WHEN g.mode='scrim' THEN p.channel_id ELSE q.channel_id END AS channel_id FROM match_games g LEFT JOIN training_encounters e ON e.guild_id=g.guild_id AND e.id=g.encounter_id LEFT JOIN training_posts p ON p.guild_id=e.guild_id AND p.id=e.post_id LEFT JOIN inhouse_reservations r ON r.guild_id=g.guild_id AND r.match_id=g.id LEFT JOIN inhouse_queues q ON q.guild_id=r.guild_id AND q.id=r.queue_id WHERE g.guild_id=? AND g.id=?", (guild_id, game_id)).fetchone()
            return row[0] if row else None

    def retry(self, guild_id, game_id):
        with self.transaction() as db:
            return bool(db.execute("UPDATE arencup_jobs SET next_attempt=0,attempts=0 WHERE guild_id=? AND game_id=? AND state IN ('pending','created') AND cancelled=0", (guild_id, game_id)).rowcount)

    def cancel_unattempted(self, guild_id, game_id):
        with self.transaction() as db:
            return bool(db.execute("UPDATE arencup_jobs SET cancelled=1 WHERE guild_id=? AND game_id=? AND state='pending' AND creation_attempted=0", (guild_id, game_id)).rowcount)

    def mark_creation_attempt(self, guild_id, game_id, payload):
        with self.transaction() as db:
            if not db.execute("UPDATE arencup_jobs SET creation_attempted=1 WHERE guild_id=? AND game_id=? AND state='pending' AND cancelled=0 AND payload=? AND EXISTS (SELECT 1 FROM match_games g WHERE g.guild_id=arencup_jobs.guild_id AND g.id=arencup_jobs.game_id AND g.is_test=0) AND EXISTS (SELECT 1 FROM arencup_config c JOIN arencup_authorizations a ON a.guild_id=c.guild_id AND a.organization_id=c.organization_id WHERE c.guild_id=arencup_jobs.guild_id AND c.organization_id=arencup_jobs.organization_id AND c.enabled=1 AND ((arencup_jobs.queue_id IS NULL AND c.scrims_enabled=1) OR (arencup_jobs.queue_id IS NOT NULL AND c.inhouse_enabled=1 AND EXISTS (SELECT 1 FROM arencup_queue_config q WHERE q.guild_id=c.guild_id AND q.queue_id=arencup_jobs.queue_id AND q.enabled=1))))", (guild_id, game_id, payload)).rowcount:
                raise ValueError("Draft job changed")

    def save_observation(self, guild_id, game_id, draft_status, payload, now=None):
        now = int(time.time()) if now is None else int(now)
        if draft_status not in ("pending", "active", "completed", "finalized", "cancelled"):
            raise ValueError("Invalid draft status")
        if not isinstance(payload, dict):
            raise ValueError("Invalid draft observation")
        result_data, lineup_data = payload.get("result") or {}, payload.get("lineup") or {}
        if not isinstance(result_data, dict) or not isinstance(lineup_data, dict):
            raise ValueError("Invalid draft observation")
        clean = {"teams": {}, "lineup": {}}
        for side in ("blue", "red"):
            team = result_data.get(side) or {}
            if not isinstance(team, dict):
                raise ValueError("Invalid draft team")
            clean["teams"][side] = {}
            for kind in ("picks", "bans"):
                rows = team.get(kind) or []
                if not isinstance(rows, list) or len(rows) > 20:
                    raise ValueError("Invalid draft picks or bans")
                clean["teams"][side][kind] = []
                for item in rows:
                    if not isinstance(item, dict):
                        raise ValueError("Invalid draft pick")
                    entry = {}
                    for field in ("championKey", "championName", "position", "finalPosition"):
                        value = item.get(field)
                        if value is not None:
                            if not isinstance(value, str) or len(value) > 100 or "http" in value.casefold():
                                raise ValueError("Invalid draft value")
                            entry[field] = value
                    clean["teams"][side][kind].append(entry)
            lineup = lineup_data.get(side) or []
            if not isinstance(lineup, list) or len(lineup) > 20:
                raise ValueError("Invalid draft lineup")
            clean["lineup"][side] = []
            for player in lineup:
                if not isinstance(player, dict):
                    raise ValueError("Invalid draft player")
                entry = {}
                for field in ("externalPlayerId", "name", "position", "role"):
                    value = player.get(field)
                    if value is not None:
                        if not isinstance(value, str) or len(value) > 100 or "http" in value.casefold():
                            raise ValueError("Invalid draft player value")
                        entry[field] = value
                clean["lineup"][side].append(entry)
        with self.transaction() as db:
            job = db.execute("SELECT state FROM arencup_jobs WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            if not job or job[0] != "created":
                raise ValueError("Draft job unavailable")
            known = {f"discord:{guild_id}:{row[0]}" for row in db.execute("SELECT user_id FROM arencup_job_players WHERE guild_id=? AND game_id=?", (guild_id, game_id))}
            for players in clean["lineup"].values():
                for player in players:
                    if player.get("externalPlayerId") not in known:
                        player.pop("externalPlayerId", None)
            canonical = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if len(canonical) > 40000:
                raise ValueError("Draft observation too large")
            db.execute("INSERT INTO arencup_observations VALUES(?,?,?,?,?) ON CONFLICT(guild_id,game_id) DO UPDATE SET draft_status=excluded.draft_status,payload=excluded.payload,updated_at=excluded.updated_at", (guild_id, game_id, draft_status, canonical, now))
            db.execute("UPDATE arencup_jobs SET draft_status=? WHERE guild_id=? AND game_id=?", (draft_status, guild_id, game_id))

    def observation(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT draft_status,payload,updated_at FROM arencup_observations WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            return {"status": row[0], "data": json.loads(row[1]), "updated_at": row[2]} if row else None

    def is_player(self, guild_id, game_id, user_id):
        with self.transaction() as db:
            return bool(db.execute("SELECT 1 FROM arencup_job_players WHERE guild_id=? AND game_id=? AND user_id=?", (guild_id, game_id, user_id)).fetchone())

    def captains(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT CASE WHEN g.mode='scrim' AND g.encounter_id IS NOT NULL THEN e.captain_a ELSE j.captain_a END AS captain_a, CASE WHEN g.mode='scrim' AND g.encounter_id IS NOT NULL THEN e.captain_b ELSE j.captain_b END AS captain_b FROM arencup_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id LEFT JOIN training_encounters e ON e.guild_id=g.guild_id AND e.id=g.encounter_id WHERE j.guild_id=? AND j.game_id=? AND j.state='created'", (guild_id, game_id)).fetchone()
            return dict(row) if row else None

    def refresh_captains(self, guild_id, game_id):
        captains = self.captains(guild_id, game_id)
        if captains is None:
            return None
        with self.transaction() as db:
            db.execute("UPDATE arencup_jobs SET delivered_a=CASE WHEN captain_a IS NOT ? THEN 0 ELSE delivered_a END, delivered_b=CASE WHEN captain_b IS NOT ? THEN 0 ELSE delivered_b END, captain_a=?,captain_b=? WHERE guild_id=? AND game_id=? AND state='created'", (captains['captain_a'], captains['captain_b'], captains['captain_a'], captains['captain_b'], guild_id, game_id))
            for user_id in (captains["captain_a"], captains["captain_b"]):
                if user_id is not None:
                    db.execute("INSERT OR IGNORE INTO arencup_job_players VALUES(?,?,?)", (guild_id, game_id, user_id))
        return captains

    def champion_stats(self, guild_id, limit=20):
        with self.transaction() as db:
            rows = db.execute("SELECT o.payload,g.status,g.result_state,g.winner,g.blue_side FROM arencup_observations o JOIN match_games g ON g.guild_id=o.guild_id AND g.id=o.game_id WHERE o.guild_id=? AND o.draft_status IN ('completed','finalized') AND g.is_test=0", (guild_id,)).fetchall()
        stats = {}
        for row in rows:
            data = json.loads(row["payload"])
            winner = ("blue" if row["winner"] == row["blue_side"] else "red") if row["status"] == "finished" and row["result_state"] == "confirmed" and row["winner"] else None
            for side in ("blue", "red"):
                for kind in ("picks", "bans"):
                    for item in data["teams"][side][kind]:
                        key = item.get("championKey")
                        if not key:
                            continue
                        score = stats.setdefault(key, {"championKey": key, "championName": item.get("championName", key), "picks": 0, "bans": 0, "wins": 0, "losses": 0})
                        score[kind] += 1
                        if kind == "picks" and winner:
                            score["wins" if side == winner else "losses"] += 1
        return sorted(stats.values(), key=lambda row: (-(row["picks"] + row["bans"]), row["championKey"]))[:max(1, min(int(limit), 100))]

    def uncaptured_games(self, limit=50, guild_ids=None):
        with self.transaction() as db:
            if guild_ids is not None and not guild_ids:
                return []
            clause = " AND g.guild_id IN (" + ",".join("?" for _ in guild_ids) + ")" if guild_ids is not None else ""
            rows = db.execute("SELECT g.guild_id,g.id AS game_id FROM match_games g JOIN arencup_config c ON c.guild_id=g.guild_id LEFT JOIN arencup_jobs j ON j.guild_id=g.guild_id AND j.game_id=g.id WHERE c.enabled=1 AND g.status='playing' AND g.is_test=0 AND j.game_id IS NULL AND ((g.mode='scrim' AND c.scrims_enabled=1) OR (g.mode='inhouse' AND c.inhouse_enabled=1 AND EXISTS(SELECT 1 FROM inhouse_reservations r JOIN arencup_queue_config q ON q.guild_id=r.guild_id AND q.queue_id=r.queue_id WHERE r.guild_id=g.guild_id AND r.match_id=g.id AND r.status='started' AND q.enabled=1)))" + clause + " ORDER BY g.created_at,g.id LIMIT ?", (*(guild_ids or ()), max(1, min(int(limit), 200)))).fetchall()
            return [dict(row) for row in rows]

    def local_result(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT g.status,g.result_state,g.winner,g.blue_side,g.is_test,(SELECT COALESCE(MAX(r.id),0) FROM match_results r WHERE r.guild_id=g.guild_id AND r.game_id=g.id) AS revision FROM match_games g WHERE g.guild_id=? AND g.id=?", (guild_id, game_id)).fetchone()
            return dict(row) if row else None

    def mark_created(self, guild_id, game_id, expected_payload, series_id, draft_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE arencup_jobs SET state='created',series_id=?,draft_id=? WHERE guild_id=? AND game_id=? AND state='pending' AND payload=?", (series_id, draft_id, guild_id, game_id, expected_payload))
            if not changed.rowcount:
                row = db.execute("SELECT state,payload,series_id,draft_id FROM arencup_jobs WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
                if not row or tuple(row) != ("created", expected_payload, series_id, draft_id):
                    raise ValueError("Draft job changed")

    def delete_user(self, user_id):
        with self.transaction() as db:
            jobs = db.execute("SELECT guild_id,game_id FROM arencup_job_players WHERE user_id=?", (user_id,)).fetchall()
            for row in jobs:
                db.execute("UPDATE arencup_jobs SET payload='{}',state='privacy' WHERE guild_id=? AND game_id=?", (row["guild_id"], row["game_id"]))
                db.execute("UPDATE arencup_jobs SET captain_a=NULL,captain_b=NULL WHERE guild_id=? AND game_id=?", (row["guild_id"], row["game_id"]))
                db.execute("DELETE FROM arencup_observations WHERE guild_id=? AND game_id=?", (row["guild_id"], row["game_id"]))
                db.execute("DELETE FROM arencup_job_players WHERE guild_id=? AND game_id=?", (row["guild_id"], row["game_id"]))
