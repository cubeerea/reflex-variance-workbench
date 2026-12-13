"""Schema management: Reflex's Alembic migrations, plus adoption of older databases.

The schema lives in ``alembic/versions/`` (created with ``reflex db init`` and
extended with ``reflex db makemigrations``). On first use the app brings the
database to the latest revision through ``reflex.model.migrate``, the same
``alembic upgrade head`` that ``reflex db migrate`` runs.

A database made before migrations existed (tables created directly from the
models, no ``alembic_version`` table) cannot be upgraded from scratch: the first
revision would try to create tables that are already there. Such a database is
*adopted*: once its schema is checked against the models it is stamped at the
head revision, and its rows are kept. One whose schema differs is refused, since
stamping it would record a schema it does not have.
"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlmodel import SQLModel

from . import models  # noqa: F401  (registers the tables on SQLModel.metadata)

ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = ROOT / "alembic.ini"
VERSION_TABLE = "alembic_version"


class SchemaDriftError(RuntimeError):
    """An unversioned database whose tables do not match the models."""


def script_directory() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))


def schema_diff(connection: sa.Connection) -> list:
    """Differences between the database and the models, as alembic reports them.

    Column types are not compared, matching ``alembic/env.py`` (``compare_type=False``).
    """
    ctx = MigrationContext.configure(connection, opts={"compare_type": False})
    return [d for d in compare_metadata(ctx, SQLModel.metadata)
            if not (d[0] == "remove_table" and d[1].name == VERSION_TABLE)]


def current_revision(engine: sa.Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def adopt_unversioned(engine: sa.Engine) -> bool:
    """Stamp a pre-migration database at head. Returns True if it was stamped.

    Does nothing to an empty database (the migrations create it) or to one that
    already records a revision (the migrations upgrade it).

    Raises:
        SchemaDriftError: The app's tables exist but differ from the models.
    """
    tables = set(sa.inspect(engine).get_table_names())
    # Judge by the recorded revision, not by the version table: Reflex's startup
    # schema check (``alembic check``) can leave an empty alembic_version behind.
    if current_revision(engine) is not None or not tables & set(SQLModel.metadata.tables):
        return False
    with engine.begin() as conn:
        diff = schema_diff(conn)
        if diff:
            raise SchemaDriftError(
                "The database has the app's tables but no migration version, and its "
                f"schema differs from the models: {diff}. Back it up, then migrate it "
                "by hand or start from an empty database.")
        MigrationContext.configure(conn).stamp(script_directory(), "head")
    return True


def ensure_schema() -> None:
    """Bring the configured database to the latest migration."""
    from reflex.model import get_engine, migrate

    adopt_unversioned(get_engine())
    migrate()
