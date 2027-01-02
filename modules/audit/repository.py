import base64
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Iterable, Optional, Sequence

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import BigInteger, Row, String, and_, case, cast, delete, func, or_, select, text, tuple_, update
from sqlalchemy.orm import Session

from common.services import signing
from config import AuthEnv
from modules.employees.model import Employee
from modules.forms.model import Form
from modules.roles.model import Role
from modules.submissions.model import Submission
from modules.units.model import Unit
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows.model import Workflow, WorkflowInstance, WorkflowVersion

from .model import AuditEvent as AE

# made by who sent a response: on an anonymous one, the actor is that person
RESPONDENT_ACTIONS = ("submission.edited", "workflow.task_resubmitted")
# made by whoever had the task, whose name can say who the sender is (_somebody_elses)
TASK_ACTIONS = (
    "workflow.task_claimed", "workflow.task_decided", "workflow.deadline_paused", "workflow.deadline_resumed",
)
# of these, the ones also made on a form task, by who can be its answerer (access.answerer_rows)
FORM_TASK_ACTIONS = ("workflow.task_claimed", "workflow.deadline_paused", "workflow.deadline_resumed")
# from one person to another: the data names both
MOVED_ACTIONS = ("workflow.task_reassigned", "workflow.task_delegated", "workflow.task_undelegated")
# somebody filled in a form for a run: its time finds that response, and so who
ANSWERED = "workflow.task_answered"
# left out of the log for an anonymous response: besides ANSWERED, that a task
# went to a delegate or came back. Next to the delegation's own entry it would
# say whose task it was, and by that who the sender is
UNTOLD = (ANSWERED, "workflow.task_delegated", "workflow.task_undelegated")


# An entry that says only its day (access.dated_rows) doesn't say its id either:
# those of the entries around it, which have their time, would give it
_SEALED = "~"


@lru_cache(maxsize=1)
def _seal() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(f"audit-cursor:{AuthEnv.JWT_SECRET}".encode()).digest()))


def stand_in(row_id: int) -> int:
    """A number for such an entry, always the same, that says nothing of its
    id. Negative, so never another entry's, and exact in JavaScript."""
    return -int(signing.keyed_hash(AuthEnv.JWT_SECRET, f"audit-entry:{row_id}")[:13], 16) - 1


def encode_cursor(row: AE, *, dated: bool = False) -> str:
    """Only the entry's id, and sealed where that isn't told."""
    if dated:
        return _SEALED + _seal().encrypt(str(row.id).encode()).decode().rstrip("=")
    return base64.urlsafe_b64encode(str(row.id).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> int:
    try:
        token = cursor.removeprefix(_SEALED)
        padded = (token + "=" * (-len(token) % 4)).encode()
        row_id = int((_seal().decrypt(padded) if token != cursor else base64.urlsafe_b64decode(padded)).decode())
    except (ValueError, UnicodeError, InvalidToken) as exc:
        raise ValueError("invalid cursor") from exc
    if not 0 < row_id < 2**63:
        raise ValueError("invalid cursor")
    return row_id


def _escaped(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _somebody_elses() -> Any:
    """Not a task whose name says who sent an anonymous response: its
    workflow never knew who that was, and didn't give it to them as the sender
    (workflow_tasks.service._names_sender, in SQL). After retention nobody can
    tell, so then it is taken for one."""
    trace = WorkflowTask.trace
    rule, moved = trace["kind"].as_string(), trace["reassigned"].as_string().is_not(None)
    unknown = (
        select(WorkflowInstance.id)
        .where(WorkflowInstance.id == WorkflowTask.instance_id, WorkflowInstance.requester_id.is_(None))
        .exists()
    )
    return and_(WorkflowTask.kind != "revision", rule.is_not(None), or_(rule != "requester", moved), unknown)


def tasks_of_others(db: Session, ids: Iterable[int], *, organisation_id: Optional[int]) -> set[int]:
    """Which of these workflow tasks have a name that doesn't tell the sender."""
    wanted = sorted(ids)
    if not wanted:
        return set()
    stmt = select(WorkflowTask.id).where(WorkflowTask.id.in_(wanted), _somebody_elses())
    if organisation_id is not None:
        stmt = stmt.where(WorkflowTask.organisation_id == organisation_id)
    return set(db.execute(stmt).scalars().all())


def form_tasks(db: Session, ids: Iterable[int], *, organisation_id: int) -> list[Row]:
    """Those of these workflow tasks that ask for a form, each as (id, node_id,
    document): the node of its version's document names the form."""
    wanted = sorted(ids)
    if not wanted:
        return []
    stmt = (
        select(WorkflowTask.id, WorkflowTask.node_id, WorkflowVersion.document)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .join(WorkflowVersion, WorkflowVersion.id == WorkflowInstance.version_id)
        .where(
            WorkflowTask.id.in_(wanted), WorkflowTask.kind == "form",
            WorkflowTask.organisation_id == organisation_id, WorkflowInstance.organisation_id == organisation_id,
        )
    )
    return list(db.execute(stmt).all())


def runs(db: Session, ids: Iterable[int], *, organisation_id: int) -> list[Row]:
    """These runs of workflows, each as (id, parent_id, requester_id, document)."""
    wanted = sorted(ids)
    if not wanted:
        return []
    stmt = (
        select(
            WorkflowInstance.id, WorkflowInstance.parent_id, WorkflowInstance.requester_id, WorkflowVersion.document,
        )
        .join(WorkflowVersion, WorkflowVersion.id == WorkflowInstance.version_id)
        .where(WorkflowInstance.id.in_(wanted), WorkflowInstance.organisation_id == organisation_id)
    )
    return list(db.execute(stmt).all())


def _response() -> Any:
    """The response an entry is about; null: none."""
    return case((AE.entity_type == "submission", AE.entity_id), else_=AE.data["submission_id"].as_integer())


def _is_named() -> Any:
    """The response an entry is about isn't anonymous now (access.anonymous_rows)."""
    anonymous = func.coalesce(func.lower(cast(Form.settings["anonymous"].as_string(), String)), "false")
    return (
        select(Submission.id)
        .join(Form, Form.id == Submission.form_id)
        .where(
            Submission.id == _response(),
            or_(
                Submission.user_id.is_not(None), Submission.customer_id.is_not(None),
                func.coalesce(Submission.respondent_key, "") == "",
            ),
            or_(Form.type != "questionnaire", anonymous.not_in(("true", "1"))),
        )
        .exists()
    )


def _sender_may_be_named() -> Any:
    """The entry's name doesn't tell the sender, or its response is a named one: the
    rule of access.anonymous_rows and access.sender_rows, for a filter. One it
    can't tell stays out, and so does every form task somebody took: which form
    it asks for, and whether that is anonymous now, is in no column."""
    task = select(WorkflowTask.id).where(
        WorkflowTask.id == cast(AE.data["task_id"].as_string(), BigInteger),
        WorkflowTask.organisation_id == AE.organisation_id,
    )
    return and_(
        or_(
            AE.action.not_in((*RESPONDENT_ACTIONS, *TASK_ACTIONS)), _is_named(),
            and_(AE.action.in_(TASK_ACTIONS), task.where(_somebody_elses()).exists()),
        ),
        or_(AE.action.not_in(FORM_TASK_ACTIONS), ~task.where(WorkflowTask.kind == "form").exists()),
    )


def _is_dated() -> Any:
    """An entry that may say only its day (access.dated_rows, in SQL). Null for
    some that may not."""
    senderless = select(WorkflowInstance.id).where(
        WorkflowInstance.id == AE.entity_id, WorkflowInstance.organisation_id == AE.organisation_id,
        WorkflowInstance.requester_id.is_(None),
    )
    # no submission_id at all: one whose details were too large to keep
    about = or_(_response().is_not(None), AE.data.is_(None), AE.data["submission_id"].is_(None))
    return and_(AE.entity_type == "workflow_instance", about, ~_is_named(), ~senderless.exists())


def _utc(at: datetime) -> datetime:
    return at.astimezone(timezone.utc) if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _day(at: datetime) -> datetime:
    """When the day of this moment began, as it is told (workflows.context.by_day)."""
    return at.replace(hour=0, minute=0, second=0, microsecond=0)


def _next_day(at: datetime) -> datetime:
    """The first beginning of a day that isn't before this moment."""
    day = _day(_utc(at))
    return day if day == _utc(at) else day + timedelta(days=1)


def list_events(
    db: Session,
    *,
    organisation_id: Optional[int],
    min_severity: Optional[int] = None,
    severities: Optional[Sequence[int]] = None,
    actions: Optional[Sequence[str]] = None,
    action_prefix: Optional[str] = None,
    exclude_action_prefixes: Sequence[str] = (),
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    actor_id: Optional[int] = None,
    workflow_id: Optional[int] = None,
    correlation_id: Optional[uuid.UUID] = None,
    occurred_from: Optional[datetime] = None,
    occurred_to: Optional[datetime] = None,
    kept: Optional[Any] = None,
    cursor: Optional[str] = None,
    limit: int = 50,
) -> tuple[list[AE], Optional[str]]:
    """Newest first, keyset-paged, so a page deep in the log costs the same as
    the first. An entry that says only its day stands after all others of that
    day, as its place among them would tell its time. `organisation_id` None means
    platform-level entries (no organisation), never "every organisation".
    `kept`: the responses the reader mustn't find out about
    (submissions.service.kept_from_subject), whose entries are left out here,
    as a page that came back shorter would tell of them."""
    stmt = select(AE)
    if organisation_id is None:
        stmt = stmt.where(AE.organisation_id.is_(None))
    else:
        stmt = stmt.where(AE.organisation_id == organisation_id)
    if min_severity is not None:
        stmt = stmt.where(AE.severity >= min_severity)
    if severities:
        stmt = stmt.where(AE.severity.in_(severities))
    if actions:
        stmt = stmt.where(AE.action.in_(actions))
    if action_prefix:
        stmt = stmt.where(AE.action.like(_escaped(action_prefix) + "%", escape="\\"))
    for prefix in exclude_action_prefixes:
        stmt = stmt.where(AE.action.not_like(_escaped(prefix) + "%", escape="\\"))
    if entity_type:
        stmt = stmt.where(AE.entity_type == entity_type)
    if entity_id is not None:
        stmt = stmt.where(AE.entity_id == entity_id)
    if actor_id is not None:
        stmt = stmt.where(AE.actor_id == actor_id)
    if workflow_id is not None:
        # the workflow itself (and its versions), and what its runs did
        stmt = stmt.where(or_(
            and_(AE.entity_type == "workflow", AE.entity_id == workflow_id),
            and_(AE.entity_type == "workflow_instance", AE.data["workflow_id"].as_integer() == workflow_id),
        ))
    if correlation_id is not None:
        stmt = stmt.where(AE.correlation_id == correlation_id)
    if kept is not None:
        stmt = stmt.where(or_(_response().is_(None), _response().not_in(kept)))
    stmt = stmt.where(or_(AE.action.not_in(UNTOLD), _response().is_(None), _is_named()))
    if actor_id is not None or correlation_id is not None:
        # both would find what the entry itself doesn't say
        stmt = stmt.where(_sender_may_be_named())
    mine = AE.organisation_id.is_(None) if organisation_id is None else AE.organisation_id == organisation_id
    dated, after, after_dated = _is_dated(), None, False
    if cursor:
        row_id, after_dated = decode_cursor(cursor), cursor.startswith(_SEALED)
        found = db.execute(select(AE.occurred_at, dated.is_(True)).where(AE.id == row_id, mine)).one_or_none()
        # an id somebody guessed: a page from there would give its time
        if found is None or (found[1] and not after_dated):
            raise ValueError("invalid cursor")
        after = (_utc(found[0]), row_id)
    newest = (AE.occurred_at.desc(), AE.id.desc())

    exact = stmt.where(dated.is_not(True))
    if occurred_from is not None:
        exact = exact.where(AE.occurred_at >= occurred_from)
    if occurred_to is not None:
        exact = exact.where(AE.occurred_at < occurred_to)
    if after is not None:
        exact = exact.where(AE.occurred_at < _day(after[0]) if after_dated else tuple_(AE.occurred_at, AE.id) < tuple_(*after))
    rows = list(db.execute(exact.order_by(*newest).limit(limit + 1)).scalars().all())

    by_day: list[AE] = []
    if correlation_id is None:  # the others of its request would give its time
        # found by the day too, or narrowing the bounds down would give the time
        of_day = stmt.where(dated.is_(True))
        if occurred_from is not None:
            of_day = of_day.where(AE.occurred_at >= _next_day(occurred_from))
        if occurred_to is not None:
            of_day = of_day.where(AE.occurred_at < _next_day(occurred_to))
        if after is not None:
            of_day = of_day.where(
                tuple_(AE.occurred_at, AE.id) < tuple_(*after) if after_dated
                else AE.occurred_at < _day(after[0]) + timedelta(days=1)
            )
        if len(rows) > limit:  # the rest belong to a later page, and aren't looked for
            of_day = of_day.where(AE.occurred_at >= _day(_utc(rows[-1].occurred_at)) + timedelta(days=1))
        by_day = list(db.execute(of_day.order_by(*newest).limit(limit + 1)).scalars().all())

    places = [((_utc(r.occurred_at), 1, r.id), r, False) for r in rows]
    # of one day, as they came: the day is all that is told of it
    places += [((_day(_utc(r.occurred_at)), 0, -n), r, True) for n, r in enumerate(by_day)]
    places.sort(key=lambda place: place[0], reverse=True)
    page = places[:limit]
    more = len(places) > limit and page
    return [r for _, r, _ in page], encode_cursor(page[-1][1], dated=page[-1][2]) if more else None


def has_workflow(db: Session, workflow_id: int, organisation_id: int) -> bool:
    stmt = select(Workflow.id).where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
    return db.scalar(stmt) is not None


def unchecked_runs(db: Session, *, before: datetime, limit: int) -> list[int]:
    """The runs with a chain not checked since `before`, as the nightly check
    takes them: one of each organisation, then the second of each, and so on,
    and of each as many that were checked before, the longest ago first, as
    those that never were. Else the new ones of every day, or of one
    organisation, could keep the old ones from ever being looked at again."""
    never = WorkflowInstance.chain_checked_at.is_(None)
    turns = (
        select(
            WorkflowInstance.id, WorkflowInstance.chain_checked_at,
            func.row_number().over(
                partition_by=(WorkflowInstance.organisation_id, never),
                order_by=(WorkflowInstance.chain_checked_at, WorkflowInstance.id),
            ).label("turn"),
        )
        .where(WorkflowInstance.chain_seq.is_not(None), or_(never, WorkflowInstance.chain_checked_at < before))
        .subquery("turns")
    )
    stmt = (
        select(turns.c.id).where(turns.c.turn <= limit)
        .order_by(turns.c.turn, turns.c.chain_checked_at.asc().nulls_last(), turns.c.id).limit(limit)
    )
    return list(db.execute(stmt).scalars().all())


def lock_unchecked_runs(db: Session, ids: Sequence[int], *, before: datetime) -> list[Row]:
    """Those of these runs not checked since `before`, held until the commit.
    Only for the nightly check's system session."""
    stmt = (
        select(
            WorkflowInstance.id, WorkflowInstance.organisation_id, WorkflowInstance.chain_seq,
            WorkflowInstance.chain_hash, WorkflowInstance.started_at,
        )
        .where(
            WorkflowInstance.id.in_(ids), WorkflowInstance.chain_seq.is_not(None),
            or_(WorkflowInstance.chain_checked_at.is_(None), WorkflowInstance.chain_checked_at < before),
        )
        .order_by(WorkflowInstance.id)
        .with_for_update(skip_locked=True, key_share=True)
    )
    return list(db.execute(stmt).all())


def chained_events(db: Session, instance_ids: Sequence[int], *, organisation_ids: set[int]) -> list[AE]:
    """Everything about these runs, also entries outside the chain."""
    stmt = select(AE).where(
        AE.organisation_id.in_(organisation_ids), AE.entity_type == "workflow_instance",
        AE.entity_id.in_(instance_ids),
    )
    return list(db.scalars(stmt))


def chained_since(db: Session) -> Optional[datetime]:
    """When the first entry that is still there was chained."""
    return db.scalar(select(func.min(AE.occurred_at)).where(
        AE.entity_type == "workflow_instance", AE.hash.is_not(None)
    ))


def recorded_findings(
    db: Session, instance_ids: Sequence[int], *, organisation_ids: set[int]
) -> set[tuple[int, int, str, int]]:
    """What the check has already recorded about these runs, as (organisation,
    instance, what, number)."""
    instance = AE.data["instance_id"].as_integer()
    stmt = select(AE.organisation_id, AE.data).where(
        AE.organisation_id.in_(organisation_ids), AE.action == "audit.tampering_found", instance.in_(instance_ids),
    )
    return {(org, data["instance_id"], data["problem"], data["seq"]) for org, data in db.execute(stmt)}


def mark_checked(db: Session, instance_ids: Sequence[int], *, at: datetime) -> None:
    # updated_at is when the run last moved, which this doesn't
    db.execute(
        update(WorkflowInstance)
        .where(WorkflowInstance.id.in_(instance_ids))
        .values(chain_checked_at=at, updated_at=WorkflowInstance.updated_at)
    )


def responses(db: Session, ids: Iterable[int], *, organisation_id: Optional[int]) -> list[Row]:
    """What says whether these responses are anonymous now. Each reads like a
    Submission and like its Form for that (submissions.service.is_anonymous_row,
    forms.behaviour.is_anonymous)."""
    wanted = sorted(ids)
    if not wanted:
        return []
    stmt = (
        select(
            Submission.id, Submission.user_id, Submission.customer_id, Submission.contact, Submission.respondent_key,
            Form.type, Form.settings,
        )
        .join(Form, Form.id == Submission.form_id)
        .where(Submission.id.in_(wanted))
    )
    if organisation_id is not None:
        stmt = stmt.where(Submission.organisation_id == organisation_id, Form.organisation_id == organisation_id)
    return list(db.execute(stmt).all())


def readable_responses(
    db: Session, ids: Iterable[int], *, organisation_id: int, every_form: bool, reader_id: int,
    conditions: Sequence[Any],
) -> set[int]:
    """Which of these responses the reader may review: of any form, or only of
    those they made, within `conditions` (submissions.service.reviewer_conditions).
    Never what they sent themselves."""
    wanted = sorted(ids)
    if not wanted:
        return set()
    stmt = (
        select(Submission.id)
        .join(Form, Form.id == Submission.form_id)
        .where(
            Submission.id.in_(wanted), Submission.organisation_id == organisation_id,
            Form.organisation_id == organisation_id, Submission.user_id.is_distinct_from(reader_id), *conditions,
        )
    )
    if not every_form:
        stmt = stmt.where(Form.created_by == reader_id)
    return set(db.scalars(stmt))


def names(
    db: Session, *, organisation_id: Optional[int], wanted: dict[str, set[int]]
) -> dict[str, dict[int, str]]:
    """Current names of the records a page mentions, one query per kind,
    limited to the reader's organisation (platform readers: any)."""
    found: dict[str, dict[int, str]] = {}

    def scoped(stmt, model):
        return stmt if organisation_id is None else stmt.where(model.organisation_id == organisation_id)

    if wanted.get("employee"):
        stmt = scoped(
            select(Employee.id, Employee.first_name, Employee.last_name).where(Employee.id.in_(wanted["employee"])),
            Employee,
        )
        found["employee"] = {
            r.id: " ".join(p for p in (r.first_name, r.last_name) if p) or f"#{r.id}" for r in db.execute(stmt)
        }
    for kind, model in (("role", Role), ("unit", Unit), ("form", Form)):
        if wanted.get(kind):
            stmt = scoped(select(model.id, model.name).where(model.id.in_(wanted[kind])), model)
            found[kind] = {r.id: r.name for r in db.execute(stmt)}
    return found


def count_failed_logins(db: Session, *, ip: str, since: datetime) -> int:
    stmt = (
        select(func.count())
        .select_from(AE)
        .where(and_(AE.action == "auth.login_failed", AE.ip == ip, AE.occurred_at >= since))
    )
    return int(db.execute(stmt).scalar_one())


def purge(db: Session, *, severity: int, before: datetime, batch_size: int) -> int:
    """Deletes one severity's entries older than `before`, a batch per
    transaction. The append-only trigger allows DELETE only while
    cx.audit_purge is on, which is set for each batch's transaction alone."""
    total = 0
    while True:
        db.execute(text("SELECT set_config('cx.audit_purge', 'on', true)"))
        batch = (
            select(AE.id)
            .where(AE.severity == severity)
            .where(AE.occurred_at < before)
            .limit(batch_size)
            .scalar_subquery()
        )
        result = db.execute(delete(AE).where(AE.id.in_(batch)))
        db.commit()
        total += result.rowcount or 0
        if (result.rowcount or 0) < batch_size:
            return total
