"""Which organisation the database lets a session see.

Row-level security compares each row's organisation with the Postgres setting
`cx.organisation_id`. This module is the only place that writes it, so this is
the place to audit.

- It's written when a transaction begins and lasts only for that transaction
  (set_config's third argument). Connections are pooled, so a plain SET would
  stay behind for whoever gets the connection next.
- The organisation comes from the caller's token, or from
  `enter_organisation` / `organisation_scope` where there is no token.
- With neither, the setting is empty and the policies match no rows.
"""

from contextlib import contextmanager
from typing import Any, Iterator, Optional

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from common import request_context

_SET = text("SELECT set_config('cx.organisation_id', :organisation_id, true)")

# keys in Session.info
SYSTEM = "cx_system"  # a session on the system engine, which policies don't limit
_ENTERED = "cx_organisation_id"  # set here, and wins over the token's
_CONNECTION = "cx_connection"  # the open transaction's connection, if it has begun
_IN_SAVEPOINT = "cx_switched_in_savepoint"  # changed inside one, in this transaction


def organisation_of(db: Session) -> Optional[int]:
    """The organisation this session works for, or None."""
    entered = db.info.get(_ENTERED)
    if entered is not None:
        return entered
    # A system session's work isn't limited to the caller's organisation (a
    # platform admin edits others'), so it only has one it was given.
    if db.info.get(SYSTEM):
        return None
    return request_context.current().organisation_id


def enter_organisation(db: Session, organisation_id: int) -> None:
    """From here on this session works for one organisation: in the transaction
    already open, if any, and in every later one. For public routes, once the
    token in the link says whose form it is.

    An ordinary session never moves from one organisation to another: that
    would let a request step outside its caller's. Loops over organisations
    run on a system session, with `organisation_scope`."""
    organisation_id = int(organisation_id)
    current = organisation_of(db)
    if current == organisation_id:
        return
    if current is not None and not db.info.get(SYSTEM):
        raise RuntimeError("this session already works for another organisation")
    _switch(db, organisation_id)


@contextmanager
def organisation_scope(db: Session, organisation_id: Optional[int]) -> Iterator[None]:
    """Works for one organisation inside the `with` block, then goes back to
    what was set before, so a job's loop never carries one organisation into
    the next. None (an event about no organisation) means none inside."""
    before = db.info.get(_ENTERED)
    try:
        if organisation_id is not None:
            enter_organisation(db, organisation_id)
        elif organisation_of(db) is None or db.info.get(SYSTEM):
            _switch(db, None)
        else:
            raise RuntimeError("this session already works for an organisation")
        yield
    except BaseException:
        try:
            _switch(db, before)
        except SQLAlchemyError:
            # The transaction failed, so nothing more can run in it. Its
            # rollback drops the setting, and the next one starts from `before`.
            pass
        raise
    _switch(db, before)


def install(maker: "sessionmaker[Any]") -> None:
    """Hooks every session this sessionmaker opens."""
    event.listen(maker, "after_begin", _after_begin)
    event.listen(maker, "after_transaction_end", _after_transaction_end)


def _switch(db: Session, organisation_id: Optional[int]) -> None:
    if db.info.get(_ENTERED) == organisation_id:
        return
    db.info[_ENTERED] = organisation_id
    connection = db.info.get(_CONNECTION)
    if connection is not None:
        if db.in_nested_transaction():
            db.info[_IN_SAVEPOINT] = True
        _write(connection, organisation_of(db))


def _write(connection: Connection, organisation_id: Optional[int]) -> None:
    value = "" if organisation_id is None else str(int(organisation_id))
    connection.execute(_SET, {"organisation_id": value})


def _after_begin(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    if transaction.nested:
        return  # a savepoint keeps the setting of the transaction around it
    session.info[_CONNECTION] = connection
    organisation_id = organisation_of(session)
    # nothing to say for a system session with no organisation: it sees them all
    if organisation_id is not None or not session.info.get(SYSTEM):
        _write(connection, organisation_id)


def _after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop(_CONNECTION, None)
        session.info.pop(_IN_SAVEPOINT, None)
    elif transaction.nested and session.info.get(_IN_SAVEPOINT):
        # Rolling back a savepoint, a failed flush's included, also undoes a
        # setting written inside it: write the one the session should have.
        try:
            _write(session.info[_CONNECTION], organisation_of(session))
        except SQLAlchemyError:
            # the whole transaction is broken: rolling it back clears the setting
            pass
