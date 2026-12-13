import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def session():
    """Fresh in-memory database per test, same tables as the app."""
    from sqlmodel import Session, SQLModel, create_engine
    from sqlalchemy.pool import StaticPool

    from workbench import models  # noqa: F401  (registers tables)
    from workbench.services import install_audit_guards

    install_audit_guards()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture()
def stub_judge():
    from engine.llm_judge import LLMJudge
    return LLMJudge(mode="stub")


@pytest.fixture()
def seed_cases():
    from engine.pipeline import load_seed_cases
    return load_seed_cases()
