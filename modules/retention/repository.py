"""Queries for data retention. Everything that touches responses or
customers is limited to one organisation_id, given by the caller from the
token (or, in the job, from the organisation being processed)."""

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import delete, func, null, select, update
from sqlalchemy.orm import Session, selectinload

from modules.customer_assignments.model import FormCustomerAssignment
from modules.customers.model import Customer
from modules.files.model import StoredFile
from modules.forms.model import Form
from modules.notifications.model import NotificationDelivery
from modules.organisations.model import Organisation
from modules.results.model import SubmissionValue
from modules.submissions.model import Submission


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
