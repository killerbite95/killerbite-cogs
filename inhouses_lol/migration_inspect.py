"""Read-only inspection for planning the ScrimsLoL to Inhouses migration.

This module never initializes or writes either database. It is not the migration.
"""

import sqlite3
from contextlib import closing
from pathlib import Path


class InspectionError(RuntimeError):
    """The source cannot be inspected safely."""


def inspect_source(path):
    """Summarize source rows without exporting identities, images or credentials."""
    source = Path(path).resolve(strict=True)
    if not source.is_file():
        raise InspectionError("Source is not a file")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        try:
            integrity = db.execute("PRAGMA quick_check").fetchall()
            if integrity != [("ok",)]:
                raise InspectionError("Source integrity check failed")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"match_games", "inhouse_queues", "inhouse_reservations", "players", "rating_games", "nan_jobs", "arencup_jobs"}
            missing = required - tables
            if missing:
                raise InspectionError("Missing required tables: " + ", ".join(sorted(missing)))
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise InspectionError("Source has invalid references")
            invalid = db.execute("SELECT 1 FROM match_games WHERE mode NOT IN ('scrim','inhouse') OR mode IS NULL LIMIT 1").fetchone()
            if invalid:
                raise InspectionError("Source contains an unknown match mode")
            invalid_rating = db.execute("SELECT 1 FROM rating_games r JOIN match_games g ON g.guild_id=r.guild_id AND g.id=r.game_id WHERE g.mode!='inhouse' LIMIT 1").fetchone()
            if invalid_rating:
                raise InspectionError("Rating history references a non-Inhouse match; manual review required")
            if db.execute("SELECT 1 FROM nan_jobs WHERE status='running' LIMIT 1").fetchone():
                raise InspectionError("Recognition jobs are still running; stop the source and inspect again")
            per_guild = {}
            queries = {
                "inhouse_matches": "SELECT guild_id,COUNT(*) FROM match_games WHERE mode='inhouse' GROUP BY guild_id",
                "scrim_matches_excluded": "SELECT guild_id,COUNT(*) FROM match_games WHERE mode='scrim' GROUP BY guild_id",
                "queues": "SELECT guild_id,COUNT(*) FROM inhouse_queues GROUP BY guild_id",
                "reservations": "SELECT guild_id,COUNT(*) FROM inhouse_reservations GROUP BY guild_id",
                "identities": "SELECT guild_id,COUNT(*) FROM players GROUP BY guild_id",
                "rating_games": "SELECT guild_id,COUNT(*) FROM rating_games GROUP BY guild_id",
                "nan_inhouse_jobs": "SELECT j.guild_id,COUNT(*) FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE g.mode='inhouse' GROUP BY j.guild_id",
                "nan_scrim_jobs_excluded": "SELECT j.guild_id,COUNT(*) FROM nan_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE g.mode='scrim' GROUP BY j.guild_id",
                "arencup_inhouse_jobs": "SELECT j.guild_id,COUNT(*) FROM arencup_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE g.mode='inhouse' GROUP BY j.guild_id",
                "arencup_scrim_jobs_excluded": "SELECT j.guild_id,COUNT(*) FROM arencup_jobs j JOIN match_games g ON g.guild_id=j.guild_id AND g.id=j.game_id WHERE g.mode='scrim' GROUP BY j.guild_id",
            }
            for name, query in queries.items():
                for guild_id, count in db.execute(query):
                    per_guild.setdefault(guild_id, {})[name] = count
            return {"guilds": per_guild, "nan_budget_requires_global_accounting": True}
        except sqlite3.DatabaseError as exc:
            raise InspectionError("Could not inspect source database") from exc
        finally:
            db.rollback()
