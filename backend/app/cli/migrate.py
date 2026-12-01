"""Bring the database schema up to date at container start: python -m app.cli.migrate

Same as ``alembic upgrade head`` with one difference. When the database is already at a
revision this build doesn't know, the database is *ahead* of the code. That happens when a
newer deploy migrated and then the platform restarted an older image. Failing there takes the
whole site down (the old image can never boot), so this logs a warning and lets the app start.
Our migrations are additive, so older code keeps working against a newer schema.

Every other migration error still fails startup, as before.

After migrating it turns on Row-Level Security for every table in the ``public`` schema that
doesn't have it. Supabase exposes ``public`` through its Data API (PostgREST) to anyone with
the project's public "anon" key; with RLS on and no policies, that API sees nothing. CareerOS
itself connects as the tables' owner, which Postgres exempts from RLS, so the app is
unaffected. Running it on every start covers tables added by later migrations.
"""

import logging
import sys
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from alembic import command
from app.core.config import get_settings

logger = logging.getLogger("careeros.migrate")
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def unknown_database_revisions(config: Config, database_url: str) -> set[str]:
    """Revisions recorded in the database that this build's migration scripts don't contain."""
    script = ScriptDirectory.from_config(config)
    known = {revision.revision for revision in script.walk_revisions()}
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            current = set(MigrationContext.configure(connection).get_current_heads())
    finally:
        engine.dispose()
    return current - known


def enable_row_level_security(database_url: str) -> list[str]:
    """Turn on RLS for every public table that lacks it; returns the tables changed.

    Postgres only (tests use SQLite). Idempotent: tables that already have RLS are skipped.
    """
    engine = create_engine(database_url)
    try:
        if engine.dialect.name != "postgresql":
            return []
        quote = engine.dialect.identifier_preparer.quote
        with engine.begin() as connection:
            tables = connection.scalars(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND NOT rowsecurity ORDER BY tablename"
                )
            ).all()
            for table in tables:
                connection.execute(
                    text(f"ALTER TABLE public.{quote(table)} ENABLE ROW LEVEL SECURITY")
                )
        return list(tables)
    finally:
        engine.dispose()


def secure_tables(database_url: str) -> None:
    """Never blocks startup: a failure is logged loudly so it gets fixed."""
    # Alembic's logging config (env.py) disables loggers that existed before it ran and sets
    # the root level to WARNING; restore ours so this outcome is always visible.
    logger.disabled = False
    logger.setLevel(logging.INFO)
    try:
        changed = enable_row_level_security(database_url)
    except Exception:
        logger.exception("Could not enable Row-Level Security on public tables")
        return
    if changed:
        logger.info("Enabled Row-Level Security on: %s", ", ".join(changed))


def run(config: Config | None = None, database_url: str | None = None) -> str:
    """Upgrade to head. Returns "upgraded" or "skipped_database_ahead"."""
    config = config or Config(str(ALEMBIC_INI))
    database_url = database_url or get_settings().database_url
    unknown = unknown_database_revisions(config, database_url)
    if unknown:
        logger.warning(
            "Database is at revision %s, which this build doesn't include: the schema is "
            "newer than this code. Skipping migrations and starting anyway.",
            ", ".join(sorted(unknown)),
        )
        secure_tables(database_url)
        return "skipped_database_ahead"
    command.upgrade(config, "head")
    secure_tables(database_url)
    return "upgraded"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)-5.5s [%(name)s] %(message)s")
    run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("Database migration failed")
        sys.exit(1)
