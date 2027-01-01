"""Queries for data retention. Everything that touches responses or
customers is limited to one organisation_id, given by the caller from the
token (or, in the job, from the organisation being processed)."""

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import String, and_, cast, delete, exists, func, null, or_, select, update
from sqlalchemy.orm import Session, selectinload

from modules.customer_assignments.model import FormCustomerAssignment
from modules.customers.model import Customer
from modules.events.model import OutboxEvent
from modules.files.model import StoredFile
from modules.forms.model import Form
from modules.notifications.model import Notification, NotificationDelivery
from modules.notifications.service import NAMES_SENDER
from modules.organisations.model import Organisation
from modules.results.model import SubmissionValue
from modules.submissions.model import Submission
from modules.workflow_tasks import repository as tasks_repository
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows.model import WorkflowInstance


def organisation_ids_with_retention(db: Session) -> list[int]:
    """The only cross-organisation query: which organisations have a period set."""
    stmt = select(Organisation.id).where(Organisation.retention_days.is_not(None)).order_by(Organisation.id)
    return list(db.execute(stmt).scalars().all())


def get_organisation(db: Session, organisation_id: int) -> Optional[Organisation]:
    return db.get(Organisation, organisation_id)


def _in_organisation(organisation_id: int):
    return Submission.form_id.in_(select(Form.id).where(Form.organisation_id == organisation_id))


def due_submission_ids(
    db: Session, *, organisation_id: int, cutoff: datetime, only_not_anonymised: bool, limit: int
) -> list[int]:
    """Responses of this organisation last touched before `cutoff`: when they
    were submitted, else when they were started."""
    stmt = select(Submission.id).where(
        _in_organisation(organisation_id),
        func.coalesce(Submission.submitted_at, Submission.started_at) < cutoff,
    )
    if only_not_anonymised:
        stmt = stmt.where(Submission.anonymised_at.is_(None))
    return list(db.execute(stmt.order_by(Submission.id).limit(limit)).scalars().all())


def customer_submission_ids(db: Session, *, organisation_id: int, customer_id: int) -> list[int]:
    stmt = select(Submission.id).where(
        _in_organisation(organisation_id), Submission.customer_id == customer_id
    ).order_by(Submission.id)
    return list(db.execute(stmt).scalars().all())


def load_submissions(db: Session, *, organisation_id: int, ids: list[int]) -> list[Submission]:
    if not ids:
        return []
    stmt = (
        select(Submission)
        .where(Submission.id.in_(ids), _in_organisation(organisation_id))
        .options(selectinload(Submission.form), selectinload(Submission.form_version))
        .order_by(Submission.id)
    )
    return list(db.execute(stmt).scalars().all())


def customer_ids_of(db: Session, *, organisation_id: int, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    stmt = select(Submission.customer_id).where(
        Submission.id.in_(ids), _in_organisation(organisation_id), Submission.customer_id.is_not(None)
    ).distinct()
    return set(db.execute(stmt).scalars().all())


def delete_submissions(db: Session, *, organisation_id: int, ids: list[int]) -> int:
    """Deletes these responses (their result rows go with them in the database)."""
    if not ids:
        return 0
    result = db.execute(
        delete(Submission)
        .where(Submission.id.in_(ids), _in_organisation(organisation_id))
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def delete_values(db: Session, *, organisation_id: int, submission_ids: list[int], question_types: set[str]) -> int:
    if not submission_ids or not question_types:
        return 0
    result = db.execute(
        delete(SubmissionValue)
        .where(
            SubmissionValue.organisation_id == organisation_id,
            SubmissionValue.submission_id.in_(submission_ids),
            SubmissionValue.question_type.in_(sorted(question_types)),
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def _stop_if_returned(db: Session, instance: WorkflowInstance) -> None:
    """One that waits for its sender to change the response would wait for
    ever: an anonymised response can't be changed any more."""
    if instance.status != "waiting" or instance.round is None:
        return
    tasks = tasks_repository.round_tasks(db, instance.id, instance.organisation_id, instance.round)
    if not any(t.kind == "revision" and t.status == "open" for t in tasks):
        return
    from modules.workflows import engine

    engine.stop(db, instance, "response_anonymised")


def clear_workflow_data(db: Session, *, organisation_id: int, submission_ids: list[int]) -> None:
    """Takes the answers and the written words out of the workflows these
    responses started: the mapped fields, who decided and what they wrote, and
    which responses their form steps got, whose sender can be the same. And
    from the workflows that one of these responses was a form step of, that it
    was: the task says who sent it."""
    if not submission_ids:
        return
    instances = db.execute(
        select(WorkflowInstance)
        .where(
            WorkflowInstance.organisation_id == organisation_id, WorkflowInstance.submission_id.in_(submission_ids),
        )
        .order_by(WorkflowInstance.id)
        .with_for_update()
    ).scalars()
    for instance in instances:
        instance.fields = {}
        instance.decisions = {
            node: {k: v for k, v in decision.items() if k not in ("comment", "by", "submission_id")}
            for node, decision in (instance.decisions or {}).items()
        }
        _stop_if_returned(db, instance)
    # their tasks too. An unfinished one still needs its assignee
    of_these = (
        WorkflowTask.organisation_id == organisation_id,
        WorkflowTask.instance_id.in_(
            select(WorkflowInstance.id).where(
                WorkflowInstance.organisation_id == organisation_id, WorkflowInstance.submission_id.in_(submission_ids),
            )
        ),
    )
    db.execute(
        update(WorkflowTask).where(*of_these)
        .values(comment=None, decided_by=None, trace={}, answer_submission_id=None)
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(WorkflowTask).where(*of_these, WorkflowTask.status.in_(("done", "cancelled")))
        .values(assignee_id=None, delegated_from_id=None, delegation_id=None)
        .execution_options(synchronize_session=False)
    )
    _forget_form_answers(db, organisation_id=organisation_id, submission_ids=submission_ids)


def _forget_form_answers(db: Session, *, organisation_id: int, submission_ids: list[int]) -> None:
    answering = (
        WorkflowTask.organisation_id == organisation_id, WorkflowTask.answer_submission_id.in_(submission_ids),
    )
    instances = db.execute(
        select(WorkflowInstance)
        .where(
            WorkflowInstance.organisation_id == organisation_id,
            WorkflowInstance.id.in_(select(WorkflowTask.instance_id).where(*answering)),
        )
        .order_by(WorkflowInstance.id)
        .with_for_update()
    ).scalars()
    for instance in instances:
        instance.decisions = {
            # who answered goes with the answer: a later step could still pass it on
            node: {k: v for k, v in decision.items() if k not in ("by", "submission_id")}
            if decision.get("submission_id") in submission_ids else decision
            for node, decision in (instance.decisions or {}).items()
        }
    db.execute(
        update(WorkflowTask).where(*answering).values(answer_submission_id=None)
        .execution_options(synchronize_session=False)
    )


def delete_workflow_messages(db: Session, *, organisation_id: int, submission_ids: list[int]) -> None:
    """The messages, sent or not, about these responses. They can quote the
    answers (their workflows', the copy to whoever sent it) or name who sent
    it ("Sara answered X"). Each has the response's id in its parameters, and
    those of the other responses it quotes (workflows.actions.notify)."""
    if not submission_ids:
        return
    wanted = [str(i) for i in submission_ids]
    links = [f"/submissions/{i}" for i in submission_ids]
    for model in (NotificationDelivery, Notification):  # a delivery points at its notification
        db.execute(
            delete(model)
            .where(
                model.organisation_id == organisation_id,
                or_(
                    # compared as text: a value that isn't a number would fail a cast to one
                    cast(model.params["submission_id"].as_string(), String).in_(wanted),
                    func.jsonb_exists_any(
                        model.params["quoted_submission_ids"], func.string_to_array(",".join(wanted), ","),
                    ),
                    # made before the name's message had the id
                    and_(model.template == NAMES_SENDER, model.link.in_(links)),
                ),
            )
            .execution_options(synchronize_session=False)
        )


def delete_events_of_removed_responses(db: Session) -> int:
    """The finished events, failed ones too, of responses that were deleted or
    anonymised: they say who sent it, and an error can quote an answer. Over
    every organisation, from the job. A pending one is left to run, and goes
    the next time: its handlers find the response gone, or without its data."""
    kept = exists().where(Submission.id == OutboxEvent.aggregate_id, Submission.anonymised_at.is_(None))
    result = db.execute(
        delete(OutboxEvent)
        .where(OutboxEvent.aggregate_type == "submission", OutboxEvent.status.in_(("done", "failed")), ~kept)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def set_choice_value(db: Session, *, organisation_id: int, submission_id: int, field_id: int, kept: Any) -> None:
    """A choice answer's results row after its "Other" text was taken out:
    the options left (None: no value), the points it earned stay."""
    values: dict[str, Any] = {"value_text": None, "value_json": null()}
    if isinstance(kept, str):
        values["value_text"] = kept
    elif kept is not None:
        values["value_json"] = kept
    db.execute(
        update(SubmissionValue)
        .where(
            SubmissionValue.organisation_id == organisation_id,
            SubmissionValue.submission_id == submission_id,
            SubmissionValue.field_id == field_id,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )


def customers_without_responses(db: Session, *, organisation_id: int, customer_ids: set[int]) -> list[Customer]:
    """Of these customers, those no response points at any more."""
    if not customer_ids:
        return []
    still = select(Submission.customer_id).where(Submission.customer_id.in_(customer_ids))
    stmt = select(Customer).where(
        Customer.organisation_id == organisation_id,
        Customer.id.in_(customer_ids),
        Customer.id.not_in(still),
    ).order_by(Customer.id)
    return list(db.execute(stmt).scalars().all())


def get_customer(db: Session, *, organisation_id: int, customer_id: int) -> Optional[Customer]:
    stmt = select(Customer).where(Customer.organisation_id == organisation_id, Customer.id == customer_id)
    return db.execute(stmt).scalar_one_or_none()


def assignments_of(db: Session, *, organisation_id: int, customer_id: int) -> list[FormCustomerAssignment]:
    stmt = select(FormCustomerAssignment).where(
        FormCustomerAssignment.organisation_id == organisation_id,
        FormCustomerAssignment.customer_id == customer_id,
    ).order_by(FormCustomerAssignment.id)
    return list(db.execute(stmt).scalars().all())


def delete_assignments(db: Session, *, organisation_id: int, customer_id: int) -> int:
    result = db.execute(
        delete(FormCustomerAssignment)
        .where(
            FormCustomerAssignment.organisation_id == organisation_id,
            FormCustomerAssignment.customer_id == customer_id,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def delete_deliveries_to(db: Session, *, organisation_id: int, addresses: list[str]) -> int:
    """Messages queued or logged for the customer's email or phone."""
    wanted = [a.strip().lower() for a in addresses if a and a.strip()]
    if not wanted:
        return 0
    result = db.execute(
        delete(NotificationDelivery)
        .where(
            NotificationDelivery.organisation_id == organisation_id,
            func.lower(NotificationDelivery.address).in_(wanted),
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def files_of_submissions(db: Session, *, organisation_id: int, submission_ids: list[int]) -> list[StoredFile]:
    if not submission_ids:
        return []
    stmt = select(StoredFile).where(
        StoredFile.organisation_id == organisation_id,
        StoredFile.attached_type == "submission",
        StoredFile.attached_id.in_(submission_ids),
        StoredFile.status != "deleted",
    ).order_by(StoredFile.id)
    return list(db.execute(stmt).scalars().all())
