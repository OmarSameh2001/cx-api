import os
from contextlib import contextmanager
from typing import Iterator

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from common import db_scope
from config import LogEnv  # noqa: F401  -- what the log may show, for the API, the worker and the scripts

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
)
# The role that row-level security doesn't limit (cx_system). Without it both
# engines use DATABASE_URL.
SYSTEM_DATABASE_URL = os.getenv("SYSTEM_DATABASE_URL") or DATABASE_URL

# Supabase's session pooler allows about 15 clients per user, and until each
# role has its own URL both engines sign in as the same one: together they stay
# within it.
# Errors end up in the log, so they leave out the values, which can be what a
# respondent wrote.
engine = create_engine(DATABASE_URL, future=True, pool_size=5, max_overflow=5, hide_parameters=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)

# A pool of its own even when both URLs are the same: a request can hold a
# connection of each, and with one pool they could all wait for each other.
# Its errors are kept in event_outbox and failed_jobs, so they leave out the
# values, which can be what a respondent wrote.
system_engine = create_engine(SYSTEM_DATABASE_URL, future=True, pool_size=2, max_overflow=3, hide_parameters=True)
SystemSession = sessionmaker(
    bind=system_engine, autoflush=False, autocommit=False, class_=Session, info={db_scope.SYSTEM: True},
)

db_scope.install(SessionLocal)
db_scope.install(SystemSession)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def system_session() -> Iterator[Session]:
    """A session that sees every organisation. Only for work that belongs to
    none, or can't know which yet: sign-in, background jobs, platform admins,
    turning a public link into its organisation, and yes/no uniqueness checks.
    tests/test_db_scope.py lists the files allowed to use it."""
    db = SystemSession()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def organisation_session(organisation_id: int) -> Iterator[Session]:
    """An ordinary session for one organisation's part of a background job:
    row-level security holds it there, as it does a request."""
    db = SessionLocal()
    try:
        db_scope.enter_organisation(db, organisation_id)
        yield db
    finally:
        db.close()


def get_system_db():
    with system_session() as db:
        yield db


from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
