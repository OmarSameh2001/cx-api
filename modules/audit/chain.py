"""The hash chain over the history of workflow instances (E4.4).

Each entry of an instance holds a sequence number, the hash of the one before
and a hash of itself; the instance holds the last number and hash, so a
history cut short is noticed. A nightly job (verify) recomputes them. Entries
from before the chain have none and are left alone.

The retention purge deletes entries by severity and age, so a missing number is
only accepted where the entry could have been old enough for that.
"""

import hashlib
import ipaddress
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from loguru import logger
from sqlalchemy.orm import Session

from config import AuditEnv

from . import repository
from .catalogue import ACTIONS
from .model import AuditEvent

ENTITY_TYPE = "workflow_instance"
FINDING = "audit.tampering_found"
# after the first chained entry, a process from before the chain may still be
# running, and adds entries without one
ROLLOUT = timedelta(days=1)


# --- hashing ----------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """A JSON value as it reads back from jsonb, which keeps neither the order
    of keys nor how a number was written (1e+20 comes back as an integer)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _address(ip: Any) -> Optional[str]:
    """inet reads back written its own way."""
    if ip is None:
        return None
    try:
        return ipaddress.ip_interface(str(ip)).compressed
    except ValueError:
        return str(ip)


def digest(event: AuditEvent) -> str:
    stored = {
        "organisation_id": event.organisation_id, "entity_type": event.entity_type, "entity_id": event.entity_id,
        "action": event.action, "severity": int(event.severity), "actor_id": event.actor_id,
        "ip": _address(event.ip),
        "correlation_id": None if event.correlation_id is None else str(event.correlation_id),
        "occurred_at": event.occurred_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "changes": _plain(event.changes), "data": _plain(event.data),
        "seq": event.chain_seq, "prev_hash": event.prev_hash,
    }
    text = json.dumps(stored, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def link(event: AuditEvent, head: Any) -> None:
    """Adds the entry to the chain of `head`, the instance it is about. The
    caller holds the instance's row (or has just made it), so that no two
    entries take the same number."""
    event.chain_seq = (head.chain_seq or 0) + 1
    event.prev_hash = head.chain_hash
    event.hash = digest(event)
    head.chain_seq, head.chain_hash = event.chain_seq, event.hash


# --- checking ---------------------------------------------------------------------


def _severities() -> set[str]:
    """Those an entry of an instance can have."""
    return {a.severity.label for name, a in ACTIONS.items() if name.startswith("workflow.")}


def _could_be_purged(after: datetime, now: datetime) -> bool:
    """Whether a missing entry, written at `after` or later, may by now be one
    the retention purge deleted."""
    days = [AuditEnv.AUDIT_RETENTION_DAYS.get(s, 0) for s in _severities()]
    return any(d > 0 and after < now - timedelta(days=d) for d in days)


def problems(
    events: Sequence[AuditEvent], *, head_seq: int, head_hash: Optional[str], started_at: datetime, now: datetime,
) -> list[tuple[str, int, Optional[int]]]:
    """What is wrong with one instance's chain, as (what, number, entry id)."""
    found: list[tuple[str, int, Optional[int]]] = []
    seq, last_hash, last_at = 0, None, started_at
    for event in sorted(events, key=lambda e: (e.chain_seq or 0, e.id or 0)):
        number = event.chain_seq or 0
        if event.hash != digest(event):
            found.append(("changed", number, event.id))
        if number == seq:
            found.append(("repeated", number, event.id))
        elif number == seq + 1:
            if event.prev_hash != last_hash:
                found.append(("broken_link", number, event.id))
        elif not _could_be_purged(last_at, now):
            found.append(("missing", seq + 1, None))
        seq, last_hash, last_at = number, event.hash, event.occurred_at
    if seq < head_seq:
        if not _could_be_purged(last_at, now):
            found.append(("missing", seq + 1, None))
    elif seq > head_seq or last_hash != head_hash:
        found.append(("head", head_seq, None))
    return found


def verify(db: Session) -> dict[str, int]:
    """Checks the instances whose turn it is (repository.unchecked_runs), a batch per transaction. Each
    is held meanwhile, so that no entry is added between reading its head and
    its entries; one that is busy waits for the next run. A finding is logged
    every time it is new and recorded once. `db` is the job's system session."""
    from . import service

    started = datetime.now(timezone.utc)
    since = repository.chained_since(db)
    counts = {"checked": 0, "found": 0}
    wanted = repository.unchecked_runs(db, before=started, limit=AuditEnv.AUDIT_VERIFY_MAX_INSTANCES)
    size = AuditEnv.AUDIT_VERIFY_BATCH_SIZE
    for batch in (wanted[i:i + size] for i in range(0, len(wanted), size)):
        runs = repository.lock_unchecked_runs(db, batch, before=started)
        if not runs:
            continue
        ids = [r.id for r in runs]
        events: dict[tuple[int, int], list[AuditEvent]] = {}
        for event in repository.chained_events(db, ids, organisation_ids={r.organisation_id for r in runs}):
            events.setdefault((event.organisation_id, event.entity_id), []).append(event)
        now = datetime.now(timezone.utc)  # a purge may have run since the check began
        known = repository.recorded_findings(db, ids, organisation_ids={r.organisation_id for r in runs})
        for run in runs:
            of_run = events.get((run.organisation_id, run.id), [])
            # the engine chains every entry, so one without a hash was put there by something else
            strays = [
                ("unchained", e.id, e.id) for e in of_run
                if e.hash is None and since is not None and e.occurred_at > since + ROLLOUT
            ]
            for what, seq, event_id in strays + problems(
                [e for e in of_run if e.hash is not None], head_seq=run.chain_seq, head_hash=run.chain_hash,
                started_at=run.started_at, now=now,
            ):
                if (run.organisation_id, run.id, what, seq) in known:
                    continue
                logger.error(
                    "audit log tampering: organisation {} workflow instance {} entry {} ({}, number {})",
                    run.organisation_id, run.id, event_id, what, seq,
                )
                data = {"instance_id": run.id, "event_id": event_id, "seq": seq, "problem": what}
                service.record(
                    db, FINDING, organisation_id=run.organisation_id, actor_id=None, ip=None, data=data,
                )
                counts["found"] += 1
        repository.mark_checked(db, ids, at=datetime.now(timezone.utc))
        db.commit()
        counts["checked"] += len(runs)
    return counts
