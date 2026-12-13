"""The Alembic revisions in alembic/versions/ must build exactly the models' schema.

``reflex db makemigrations`` writes a revision when a model changes; these tests
fail if someone changes a model and forgets to, or edits a revision so it no
longer matches. They run the revision scripts against throwaway SQLite files,
so they never touch the configured database.
"""

from __future__ import annotations

import sqlalchemy as sa
import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from sqlmodel import Session, SQLModel

from workbench import db
from workbench.models import ReconciliationBatch


@pytest.fixture()
def engine(tmp_path):
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    yield eng
    eng.dispose()


def upgrade_to_head(engine: sa.Engine) -> None:
    """``alembic upgrade head`` against ``engine``, without env.py and rxconfig."""
    config = Config(str(db.ALEMBIC_INI))
    script = db.script_directory()
    with engine.begin() as conn, EnvironmentContext(
            config, script, destination_rev="head",
            fn=lambda rev, _ctx: script._upgrade_revs("head", rev)) as env:
        env.configure(connection=conn, target_metadata=SQLModel.metadata,
                      render_as_batch=True)
        with env.begin_transaction():
            env.run_migrations()


def test_one_head():
    assert len(db.script_directory().get_heads()) == 1


def test_revisions_build_the_models_schema(engine):
    upgrade_to_head(engine)
    with engine.connect() as conn:
        assert db.schema_diff(conn) == []
    assert db.current_revision(engine) == db.script_directory().get_current_head()


def test_fresh_and_versioned_databases_are_left_to_migrate(engine):
    assert db.adopt_unversioned(engine) is False  # empty
    upgrade_to_head(engine)
    assert db.adopt_unversioned(engine) is False  # already versioned


def test_pre_migration_database_is_adopted_with_its_rows(engine):
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(ReconciliationBatch(batch_name="legacy", source="seed", acting_role="analyst",
                                  judge_mode="stub"))
        s.commit()
    assert db.current_revision(engine) is None

    assert db.adopt_unversioned(engine) is True
    assert db.current_revision(engine) == db.script_directory().get_current_head()
    upgrade_to_head(engine)  # nothing left to apply, and no "table exists" error
    with Session(engine) as s:
        assert s.get(ReconciliationBatch, 1).batch_name == "legacy"
    assert db.adopt_unversioned(engine) is False


def test_adopted_even_if_an_empty_version_table_exists(engine):
    """Reflex's startup ``alembic check`` creates alembic_version with no row."""
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
    assert db.adopt_unversioned(engine) is True
    assert db.current_revision(engine) == db.script_directory().get_current_head()
    upgrade_to_head(engine)


def test_drifted_pre_migration_database_is_refused(engine):
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP INDEX ix_variancerecord_case_id"))
    with pytest.raises(db.SchemaDriftError):
        db.adopt_unversioned(engine)
    assert db.current_revision(engine) is None
