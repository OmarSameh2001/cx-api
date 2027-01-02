"""Reading a table of an organisation's own database (T4.6.5).

The host is an admin's text, so the same rules as safe_http's hold: every
address it has must be a public one, and the one checked is the one connected
to. TLS is always asked for. Every transaction is read-only, and a user who
could write anything is refused when the connection is set up. `_Relay` ends
a call that takes too long or says too much, whatever the server does.

Nothing a server says reaches a person: an error is one of Failure's codes.
"""

import re
import select
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Optional, Sequence

import certifi
import psycopg2
import pymysql
from loguru import logger
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from common.services import safe_http
from config import ConnectorsEnv, DatasetsEnv as Env

from .reader import MAX_COLUMNS, key_of

# by what information_schema calls them
_TYPES = {
    "postgres": {
        **dict.fromkeys(("smallint", "integer", "bigint", "numeric", "real", "double precision"), "number"),
        **dict.fromkeys(("text", "character varying", "character", "uuid"), "text"),
        "boolean": "boolean", "date": "date", "timestamp without time zone": "date",
        "timestamp with time zone": "datetime",
    },
    "mysql": {
        **dict.fromkeys(("tinyint", "smallint", "mediumint", "int", "bigint", "decimal", "float", "double"), "number"),
        **dict.fromkeys(("char", "varchar", "tinytext", "text", "mediumtext", "longtext", "enum"), "text"),
        **dict.fromkeys(("date", "datetime"), "date"), "timestamp": "date",
    },
}
# a table or column that is gone, a right that is, a query that took too long
_CHANGED = {"42P01", "42703", "3F000", 1054, 1146, 1049}
_DENIED = {"42501", 1142, 1143, 1044}
_TIMEOUT = {"57014", 3024, 1969, 2013}
# what a MySQL user who only reads may hold
_READS = {"USAGE", "SELECT", "SHOW VIEW", "SHOW DATABASES"}


# of one connection: 10,000 rows of a chart are far less
MAX_ANSWER_BYTES = 16 * 1024 * 1024
# and until a chart's own question: signing in, and what columns there are
MAX_SETUP_BYTES = 1024 * 1024


class Failure(Exception):
    """`code`: unsafe, unreachable, timeout, too_large, changed, denied, writable or failed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Target:
    kind: str  # postgres or mysql
    host: str
    port: int
    database: str
    username: str
    password: str
    table: str  # "schema.table", or "table" in the usual schema
    verify_tls: bool = True

    def __repr__(self) -> str:  # never the password, in a log or a trace
        return f"Target({self.kind})"

    @property
    def place(self) -> tuple[str, str]:
        schema, _, table = self.table.rpartition(".")
        return schema or ("public" if self.kind == "postgres" else self.database), table


class _Relay:
    """A way to the server on this machine, for the driver to use in its
    place. All that is said passes through here, encrypted or not, so the time
    and the size of it have an end whatever the server or the driver does: a
    driver's own timeout starts again with every byte, and it keeps an answer
    whole before anyone can look at it."""

    def __init__(self, address: str, port: int, seconds: float):
        self.may_say = MAX_SETUP_BYTES
        self.ended: Optional[str] = None  # why it was cut off: timeout or too_large
        self._ends = time.monotonic() + seconds
        self._server = socket.create_connection((address, port), Env.DATASETS_CONNECT_TIMEOUT_SECONDS)
        try:
            self._door = socket.create_server(("127.0.0.1", 0), backlog=1)
        except OSError:
            self._server.close()
            raise
        self.port = self._door.getsockname()[1]
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        driver = None
        try:
            self._door.settimeout(Env.DATASETS_CONNECT_TIMEOUT_SECONDS)
            driver, _ = self._door.accept()
            self._pass_on(driver)
        except OSError:
            pass  # either side hung up, which the driver notices
        finally:
            for sock in (driver, self._server, self._door):
                if sock is not None:
                    sock.close()

    def _pass_on(self, driver: socket.socket) -> None:
        received = 0
        while not self._stopped.is_set():
            left = self._ends - time.monotonic()
            if left <= 0:
                self.ended = "timeout"
                return
            # short, so that stop() is noticed
            ready, _, _ = select.select([driver, self._server], [], [], min(left, 0.5))
            for sock in ready:
                data = sock.recv(65536)
                if not data:
                    return
                if sock is self._server:
                    received += len(data)
                    if received > self.may_say:
                        self.ended = "too_large"
                        return
                other = driver if sock is self._server else self._server
                other.settimeout(max(left, 0.1))
                other.sendall(data)

    def stop(self) -> None:
        self._stopped.set()
        self._thread.join(2)


def _addresses(target: Target) -> list[str]:
    try:
        return safe_http.resolve(target.host, target.port)
    except safe_http.UnsafeUrl as exc:
        raise Failure("unreachable" if exc.code == "unresolvable" else "unsafe") from None


def _postgres(target: Target, port: int) -> Any:
    tls: dict[str, Any] = {"sslmode": "require"}
    if target.verify_tls:
        tls = {"sslmode": "verify-full", "sslrootcert": certifi.where()}
    elif ConnectorsEnv.CONNECTORS_ALLOW_PRIVATE_URLS:
        tls = {"sslmode": "prefer"}  # a stand-in on this machine has no TLS
    conn = psycopg2.connect(
        # the host is whose certificate is asked for
        host=target.host, hostaddr="127.0.0.1", port=port, dbname=target.database, user=target.username,
        password=target.password, connect_timeout=Env.DATASETS_CONNECT_TIMEOUT_SECONDS, gssencmode="disable",
        application_name="cx", **tls,
    )
    conn.set_session(readonly=True)
    return conn


def _mysql(target: Target, port: int) -> Any:
    context = ssl.create_default_context(cafile=certifi.where())
    if not target.verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    conn = pymysql.connect(
        host=target.host, user=target.username, password=target.password, database=target.database,
        charset="utf8mb4", ssl=context, local_infile=False, defer_connect=True,
    )
    # else a server that says it has no TLS would get the password without it
    conn._ssl_required = target.verify_tls or not ConnectorsEnv.CONNECTORS_ALLOW_PRIVATE_URLS
    sock = socket.create_connection(("127.0.0.1", port), Env.DATASETS_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.connect(sock)
    except BaseException:
        sock.close()
        raise
    return conn


def _code(exc: BaseException) -> Any:
    orig = getattr(exc, "orig", exc)
    return getattr(orig, "pgcode", None) or next(iter(getattr(orig, "args", ())), None)


@contextmanager
def connect(target: Target, *, seconds: float) -> Iterator[tuple[Connection, _Relay]]:
    """A read-only connection whose whole use may take `seconds`, and the relay it goes through. Raises Failure."""
    address = _addresses(target)[0]
    try:
        relay = _Relay(address, target.port, seconds)
    except OSError:
        raise Failure("unreachable") from None
    try:
        raw = (_postgres if target.kind == "postgres" else _mysql)(target, relay.port)
    except Exception as exc:  # a server can say anything, and a driver choke on it in many ways
        relay.stop()
        logger.info("dataset database: no connection ({})", type(exc).__name__)
        raise Failure(relay.ended or "unreachable") from None
    engine = create_engine(
        "postgresql+psycopg2://" if target.kind == "postgres" else "mysql+pymysql://",
        creator=lambda: raw, poolclass=NullPool, hide_parameters=True,
    )
    try:
        with engine.connect() as db:
            _limit(db, target.kind, seconds)
            yield db, relay
    except Failure:
        raise
    except (SQLAlchemyError, psycopg2.Error, pymysql.MySQLError, OSError, ValueError, OverflowError) as exc:
        # ValueError: also a date that Python has no word for, as 44 BC
        code = _code(exc)
        logger.info("dataset database: {} ({})", type(exc).__name__, code if isinstance(code, int) else str(code)[:5])
        if relay.ended is not None:
            raise Failure(relay.ended) from None
        if code in _TIMEOUT:
            raise Failure("timeout") from None
        if code in _CHANGED:
            raise Failure("changed") from None
        raise Failure("denied" if code in _DENIED else "failed") from None
    finally:
        relay.stop()
        try:
            raw.close()
        except Exception:  # already closed, by the engine or the relay
            pass
        engine.dispose()


def _limit(db: Connection, kind: str, seconds: float) -> None:
    ms = int(seconds * 1000)
    if kind == "postgres":
        # LOCAL: behind a pooler the setting must not stay for the next client
        db.execute(text(f"SET LOCAL statement_timeout = {ms}"))
        return
    try:
        db.execute(text(f"SET SESSION max_execution_time = {ms}"))
    except DBAPIError:  # MariaDB's own name for it
        db.execute(text(f"SET SESSION max_statement_time = {ms / 1000}"))
    db.rollback()
    db.execute(text("SET SESSION TRANSACTION READ ONLY"))
    db.rollback()


# --- setting one up ----------------------------------------------------------------


def reads_only(grants: Sequence[str]) -> bool:
    """Whether SHOW GRANTS lists nothing but reading. A role's name says
    nothing of what it may do, so one is refused."""
    for grant in grants:
        found = re.match(r"GRANT (.+?) ON ", re.sub(r"\([^)]*\)", "", grant), re.IGNORECASE)
        if found is None or "WITH GRANT OPTION" in grant.upper():
            return False
        if not {p.strip().upper() for p in found[1].split(",")} <= _READS:
            return False
    return bool(grants)


_PG_WRITES = text("""
    SELECT (SELECT rolsuper OR rolcreaterole OR rolcreatedb FROM pg_roles WHERE rolname = current_user)
        OR EXISTS (
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'f') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_%'
              AND (has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
                   OR has_any_column_privilege(c.oid, 'INSERT, UPDATE'))
        )
""")


def _ensure_reads_only(db: Connection, kind: str) -> None:
    if kind == "postgres":
        writes = db.scalar(_PG_WRITES) is not False
    else:
        writes = not reads_only([str(row[0]) for row in db.execute(text("SHOW GRANTS"))])
    if writes:
        raise Failure("writable")


def columns_of(target: Target, *, seconds: float) -> list[dict[str, str]]:
    """The table's columns a chart can use, once the user is one who only
    reads. Those of other types (JSON, binary...) are left out."""
    schema, table = target.place
    with connect(target, seconds=seconds) as (db, _):
        _ensure_reads_only(db, target.kind)
        found = db.execute(text(
            "SELECT column_name AS name, data_type AS type FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :name ORDER BY ordinal_position LIMIT 1000"
        ), {"schema": schema, "name": table}).all()
    types = _TYPES[target.kind]
    columns = [
        {"key": key_of(str(name)), "name": str(name), "type": types[str(type_).lower()]}
        for name, type_ in found if str(type_).lower() in types
    ]
    if not columns:
        raise Failure("changed")
    return columns[:MAX_COLUMNS]


def run(target: Target, statement: Any, *, seconds: float) -> list[dict[str, Any]]:
    with connect(target, seconds=seconds) as (db, relay):
        relay.may_say = MAX_ANSWER_BYTES
        if target.kind == "mysql":
            # row by row: else the driver makes objects of all it is sent first
            db = db.execution_options(stream_results=True)
        return [dict(row) for row in db.execute(statement).mappings().fetchmany(10_001)]


def target_of(kind: str, config: dict[str, Any], password: Optional[str]) -> Target:
    return Target(kind=kind, password=password or "", **{
        k: config[k] for k in ("host", "port", "database", "username", "table", "verify_tls")
    })
