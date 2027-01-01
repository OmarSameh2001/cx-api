"""Real rows for a query to run on: an in-memory SQLite with only the tables a
test names, their columns taken from the models. It has no row locks and no
row-level security."""

import json

import pytest
from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from common import db_scope


def jsonb_extract_path_text(document, *path):
    """Postgres's own, which SQLite hasn't: a list's last item is "-1"."""
    value = json.loads(document)
    for step in path:
        try:
            value = value[int(step)] if isinstance(value, list) else value[step]
        except (IndexError, KeyError, TypeError, ValueError):
            return None
    return value if value is None or isinstance(value, str) else json.dumps(value)


def jsonb_set(document, path, value):
    """Postgres's own too, for a key at the top: "{name}"."""
    return json.dumps({**json.loads(document), path.strip("{}"): json.loads(value)})


def jsonb_exists_any(document, texts):
    """Whether a JSON list holds one of these texts; string_to_array leaves them as they are."""
    return document is not None and not set(json.loads(document) or ()).isdisjoint(texts.split(","))


class Rows:
    def __init__(self, engine):
        self.engine = engine
        # as db.SystemSession, without its hook: SQLite has no set_config
        self.session = sessionmaker(bind=engine, autoflush=False, class_=Session, info={db_scope.SYSTEM: True})

    def tables(self, *models):
        with self.engine.begin() as connection:
            for model in models:
                columns = ", ".join(
                    f'"{c.name}" {"INTEGER PRIMARY KEY" if c.name == "id" else ""}' for c in model.__table__.columns
                )
                connection.exec_driver_sql(f"CREATE TABLE {model.__tablename__} ({columns})")

    def add(self, model, *values):
        with self.engine.begin() as connection:
            for row in values:
                connection.execute(insert(model.__table__).values(**row))

    def all(self, model, *columns):
        """The rows by id, as tuples of these columns."""
        with self.engine.connect() as connection:
            return [tuple(r) for r in connection.execute(select(*columns).order_by(model.id))]


@pytest.fixture
def rows():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def connected(raw, record):
        raw.create_function("jsonb_extract_path_text", -1, jsonb_extract_path_text)
        raw.create_function("jsonb_exists_any", 2, jsonb_exists_any)
        raw.create_function("string_to_array", 2, lambda text, between: text)

    yield Rows(engine)
    engine.dispose()
