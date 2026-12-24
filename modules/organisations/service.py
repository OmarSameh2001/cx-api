from typing import Optional

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.roles import service as roles_service
from modules.subscriptions import service as subscriptions

from . import repository
from .dto import OrganisationBranding, OrganisationCreate, OrganisationUpdate, RespondentBrand
from .model import Organisation

# Billing and integration fields only the platform may change.
PLATFORM_ONLY_FIELDS = ("subscription_end", "subscription_plan_id", "external_id")


def _ensure_organisation(db: Session, org_id: int) -> Organisation:
    org = repository.get_organisation(db, org_id)
    if org is None:
        raise AppError(404, "organisations.not_found")
    return org


def _ensure_visible(db: Session, org_id: int, viewer: EmployeePrincipal) -> Organisation:
    # Another organisation is reported as missing, so its existence does not leak.
    if not viewer.is_platform_admin and org_id != viewer.organisation_id:
        raise AppError(404, "organisations.not_found")
    return _ensure_organisation(db, org_id)


def list_organisations(
    db: Session, *, viewer: EmployeePrincipal, limit: int, offset: int
) -> tuple[list[Organisation], int]:
    if not viewer.is_platform_admin:
        own = repository.get_organisation(db, viewer.organisation_id)
        items = [own] if own is not None and offset == 0 else []
        return items, 1 if own is not None else 0
    items = repository.list_organisations(db, limit=limit, offset=offset)
    total = repository.count_organisations(db)
    return items, total


def get_organisation(db: Session, org_id: int, *, viewer: EmployeePrincipal) -> Organisation:
    return _ensure_visible(db, org_id, viewer)


def create_organisation(db: Session, *, payload: OrganisationCreate) -> Organisation:
    if payload.external_id:
        existing = repository.get_organisation_by_external_id(db, payload.external_id)
        if existing:
            raise AppError(409, "employees.external_id_in_use")
    subscriptions.ensure_plan_exists(db, payload.subscription_plan_id)
    org = repository.create_organisation(
        db,
        name=payload.name,
        logo=payload.logo,
        industry=payload.industry,
        contact_info=payload.contact_info,
        subscription_end=payload.subscription_end,
        subscription_plan_id=payload.subscription_plan_id,
        external_id=payload.external_id,
    )
    # Same transaction: an organisation never exists without its roles.
    roles_service.seed_default_roles(db, organisation_id=org.id)
    audit.record_created(db, org)
    db.commit()
    return repository.get_organisation(db, org.id)


def update_organisation(
    db: Session, org_id: int, *, payload: OrganisationUpdate, viewer: EmployeePrincipal
) -> Organisation:
    org = _ensure_visible(db, org_id, viewer)
    if not viewer.is_platform_admin and not viewer.is_admin:
        raise AppError(403, "organisations.admin_only")
    data = payload.model_dump(exclude_unset=True)
    if not data:
        return org
    if not viewer.is_platform_admin:
        # Compare to the stored value so a form that echoes it back still saves.
        changed = [f for f in PLATFORM_ONLY_FIELDS if f in data and data[f] != getattr(org, f)]
        if changed:
            raise AppError(403, "organisations.platform_fields", changed=', '.join(changed))
        for f in PLATFORM_ONLY_FIELDS:
            data.pop(f, None)
    if data.get("name") is None:
        data.pop("name", None)  # an explicit null can't blank the name
    if data.get("subscription_plan_id") is not None:
        subscriptions.ensure_plan_exists(db, data["subscription_plan_id"])
    if "branding" in data:
        # only the colours set; null or {} goes back to the app's own
        data["branding"] = {k: v for k, v in (data["branding"] or {}).items() if v}
    before = audit.snapshot(org)
    if "logo_file_id" in data:
        _set_logo_file(db, org, data.pop("logo_file_id"), viewer)
    if "external_id" in data and data["external_id"]:
        existing = repository.get_organisation_by_external_id(db, data["external_id"])
        if existing and existing.id != org_id:
            raise AppError(409, "employees.external_id_in_use")
    repository.update_organisation(db, org, data=data)
    audit.record_changes(db, org, before)
    db.commit()
    return repository.get_organisation(db, org_id)


def _set_logo_file(db: Session, org: Organisation, file_id: Optional[int], viewer: EmployeePrincipal) -> None:
    """Swaps the uploaded logo; the old one is deleted with this change."""
    from modules.files import service as files

    if file_id == org.logo_file_id:
        return
    new = None
    if file_id is not None:
        new = files.get(db, file_id=file_id, actor=viewer)
        if new.purpose != "org_logo" or new.organisation_id != org.id:
            raise AppError(422, "organisations.bad_logo")
        files.attach(db, new, attached_type="organisation", attached_id=org.id)
    if org.logo_file_id is not None:
        old = files.repository.get_file(db, org.logo_file_id)
        if old is not None:
            files.discard(db, old)
    org.logo_file_id = new.id if new else None


def logo_links(db: Session, org: Organisation) -> Optional[tuple[str, Optional[str]]]:
    """(logo link, thumbnail link) for an uploaded logo, else None."""
    if not org.logo_file_id:
        return None
    from modules.files import repository as files_repository
    from modules.files import service as files

    file = files_repository.get_file(db, org.logo_file_id)
    if file is None or file.status != "ready":
        return None
    try:
        url, _ = files.signed_link_for(file, inline=True)
        thumb = files.signed_link_for(file, variant="thumb", inline=True)[0] if (file.variants or {}).get("thumb") else None
    except HTTPException:
        return None  # storage down: show no logo rather than fail the page
    return url, thumb


def brand_for(db: Session, organisation_id: int) -> Optional[RespondentBrand]:
    """The organisation's name, logo and colours, for the respondent pages of
    its own forms (T2.10.16). Respondents aren't signed in to it, so this is
    only what the organisation shows them; called with the form's own
    organisation id."""
    org = repository.get_organisation(db, organisation_id)
    if org is None:
        return None
    links = logo_links(db, org)
    try:
        colours = OrganisationBranding.model_validate(org.branding or {})
    except ValueError:
        colours = OrganisationBranding()
    return RespondentBrand(
        name=org.name, logo=links[0] if links else org.logo,
        primary_color=colours.primary_color, background_color=colours.background_color,
    )


def delete_organisation(db: Session, org_id: int) -> None:
    """Deletes an empty organisation, with the roles and files it came with.
    One that has anything in it is refused, saying what."""
    from modules.files import service as files

    org = _ensure_organisation(db, org_id)
    repository.lock_organisation(db, org_id)
    contents = repository.contents(db, org_id)
    if any(contents.values()):
        raise AppError(
            409, "organisations.not_empty", employees=contents["employees"], units=contents["units"],
            customers=contents["customers"], forms=contents["forms"], tenants=contents["tenants"],
            data_tables=contents["data_tables"],
        )
    # the file rows go with the organisation; their stored bytes are
    # deleted once that has committed
    stored = files.stored_objects_of_organisations(db, [org.id])
    audit.record_deleted(db, org)
    org.logo_file_id = None
    db.flush()
    try:
        repository.delete_organisation(db, org)
        db.commit()
    except IntegrityError:
        # something not counted above still points at it
        db.rollback()
        raise AppError(409, "organisations.in_use")
    files.delete_stored_objects(stored)
