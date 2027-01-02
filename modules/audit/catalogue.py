"""What the audit log records: severities, actions, and the fields tracked
per kind of record. Everything about the audit log that changes as the app
grows is in this file.

- To record a new kind of event, add one line to ACTIONS.
- To give a model a change log, add one Tracked entry to TRACKED (like
  Odoo's `tracking=True`): `audit.snapshot(obj)` before a change and
  `audit.record_changes(db, obj, before)` after it record exactly the tracked
  fields that changed, with their old and new values.
"""

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Optional


class Severity(IntEnum):
    """Stored as a small integer, so "warning and above" is one comparison
    and an index can cover it."""

    DEBUG = 1
    INFO = 2
    NOTICE = 3  # normal but worth noticing: a publish, a new role
    WARNING = 4  # security-relevant: permissions, answer keys, failed sign-ins
    ERROR = 5  # something is probably wrong: many failed sign-ins from one IP
    CRITICAL = 6  # platform-level power changed hands

    @property
    def label(self) -> str:
        return self.name.lower()

    @classmethod
    def parse(cls, value: "str | int | Severity") -> "Severity":
        if isinstance(value, Severity):
            return value
        if isinstance(value, int):
            return cls(value)
        return cls[value.strip().upper()]


@dataclass(frozen=True)
class Action:
    severity: Severity
    label: str


S = Severity

ACTIONS: dict[str, Action] = {
    # --- sign-in ---------------------------------------------------------------
    "auth.login": Action(S.INFO, "Signed in"),
    # raised to ERROR when one IP fails AUDIT_FAILED_LOGIN_ALERT times in a window
    "auth.login_failed": Action(S.WARNING, "Sign-in failed"),
    "auth.login_blocked": Action(S.WARNING, "Sign-in to a disabled account"),
    "auth.logout": Action(S.INFO, "Signed out"),
    "auth.logout_all": Action(S.NOTICE, "Signed out everywhere"),
    # password reset and change (modules/passwords)
    "auth.password_reset_requested": Action(S.INFO, "Password reset link requested"),
    "auth.password_reset_link_sent": Action(S.NOTICE, "Password reset link sent by an admin"),
    "auth.password_reset": Action(S.WARNING, "Password reset with an emailed link"),
    "auth.password_changed": Action(S.NOTICE, "Password changed"),
    # Google, Microsoft... accounts used to sign in (E1.11)
    "auth.identity_linked": Action(S.WARNING, "Sign-in account linked"),
    "auth.identity_unlinked": Action(S.NOTICE, "Sign-in account removed"),
    "auth.identity_link_failed": Action(S.WARNING, "Linking a sign-in account failed"),
    # --- roles and permissions -------------------------------------------------
    "role.created": Action(S.NOTICE, "Role created"),
    "role.updated": Action(S.NOTICE, "Role changed"),
    "role.deleted": Action(S.WARNING, "Role deleted"),
    "role.permissions_changed": Action(S.WARNING, "Role permissions changed"),
    "permission.created": Action(S.NOTICE, "Permission added to the catalogue"),
    "permission.deleted": Action(S.WARNING, "Permission removed from the catalogue"),
    # --- people and structure --------------------------------------------------
    "employee.created": Action(S.NOTICE, "Employee added"),
    "employee.updated": Action(S.INFO, "Employee changed"),
    "employee.deleted": Action(S.WARNING, "Employee removed"),
    "unit.created": Action(S.INFO, "Unit added"),
    "unit.updated": Action(S.INFO, "Unit changed"),
    "unit.deleted": Action(S.NOTICE, "Unit removed"),
    "unit.calendar_changed": Action(S.NOTICE, "Unit's business calendar changed"),
    "unit.calendar_removed": Action(S.NOTICE, "Unit returned to the organisation's calendar"),
    # who is assigned to which unit (assignments)
    "assignment.created": Action(S.INFO, "Assignment added"),
    "assignment.updated": Action(S.INFO, "Assignment changed"),
    "assignment.deleted": Action(S.NOTICE, "Assignment removed"),
    "lookup_list.created": Action(S.INFO, "Answer list added"),
    "lookup_list.updated": Action(S.INFO, "Answer list changed"),
    "lookup_list.deleted": Action(S.NOTICE, "Answer list removed"),
    # the organisation's own domains for respondent pages (T2.10.17)
    "custom_domain.added": Action(S.NOTICE, "Custom domain added"),
    "custom_domain.status_changed": Action(S.NOTICE, "Custom domain verified or unverified"),
    "custom_domain.removed": Action(S.NOTICE, "Custom domain removed"),
    # kiosk tablets at branches (T2.10.18)
    "kiosk.created": Action(S.INFO, "Kiosk added"),
    "kiosk.updated": Action(S.INFO, "Kiosk changed"),
    "kiosk.deleted": Action(S.NOTICE, "Kiosk removed"),
    "kiosk.pairing_started": Action(S.NOTICE, "Kiosk pairing code made"),
    "kiosk.paired": Action(S.NOTICE, "Kiosk tablet paired"),
    # connections to outside systems such as Odoo (T2.10.20); the credential is never logged
    "connector.created": Action(S.NOTICE, "Connection to an outside system added"),
    "connector.updated": Action(S.NOTICE, "Connection to an outside system changed"),
    "connector.deleted": Action(S.NOTICE, "Connection to an outside system removed"),
    "connector.secret_changed": Action(S.WARNING, "Connection credential replaced"),
    "connector.link_retried": Action(S.INFO, "Failed response sent again"),
    # workflows (E3.3); the document itself is never logged
    "workflow.created": Action(S.INFO, "Workflow created"),
    "workflow.updated": Action(S.INFO, "Workflow draft changed"),
    "workflow.published": Action(S.NOTICE, "Workflow published"),
    "workflow.retired": Action(S.NOTICE, "Workflow retired"),
    # what a running workflow did (E3.4), in the history of its instance: ids,
    # counts and codes, never an answer or who sent an anonymous response
    "workflow.instance_started": Action(S.INFO, "Workflow started for a response"),
    "workflow.step": Action(S.INFO, "Workflow step done"),
    # what people did in it (E3.5): the outcome, never the comment
    "workflow.task_claimed": Action(S.INFO, "Workflow task claimed"),
    "workflow.task_decided": Action(S.INFO, "Workflow task decided"),
    "workflow.task_resubmitted": Action(S.INFO, "Returned response sent again"),
    "workflow.task_reassigned": Action(S.NOTICE, "Workflow task given to someone else"),
    # by a delegation (E4.2): to the delegate, and back once that is over
    "workflow.task_delegated": Action(S.NOTICE, "Workflow task delegated"),
    "workflow.task_undelegated": Action(S.NOTICE, "Delegated task returned to its owner"),
    # a form step (E4.1): by nobody, as the response says who sent it
    "workflow.task_answered": Action(S.INFO, "Workflow form filled in"),
    # a step's deadline (E3.6), by the deadline job
    "workflow.deadline_reminded": Action(S.INFO, "Workflow deadline reminder sent"),
    "workflow.deadline_passed": Action(S.NOTICE, "Workflow deadline passed"),
    # its clock, by whoever has the task or looks after the workflows (E4.2)
    "workflow.deadline_paused": Action(S.NOTICE, "Workflow deadline paused"),
    "workflow.deadline_resumed": Action(S.NOTICE, "Workflow deadline resumed"),
    "workflow.instance_finished": Action(S.INFO, "Workflow finished"),
    "workflow.instance_failed": Action(S.WARNING, "Workflow stopped on an error"),
    # by hand (E4.1)
    "workflow.instance_retried": Action(S.NOTICE, "Stopped workflow started again"),
    "workflow.instance_cancelled": Action(S.NOTICE, "Workflow cancelled"),
    # who does whose tasks for a while (E4.2): ids and times only
    "delegation.created": Action(S.NOTICE, "Delegation set up"),
    "delegation.ended": Action(S.NOTICE, "Delegation ended"),
    # data tables (T3.4.5); rows are logged with column keys, never values
    "data_table.created": Action(S.NOTICE, "Data table created"),
    "data_table.updated": Action(S.NOTICE, "Data table changed"),
    "data_table.deleted": Action(S.WARNING, "Data table deleted"),
    "data_table.row_created": Action(S.INFO, "Data table row added"),
    "data_table.row_updated": Action(S.INFO, "Data table row changed"),
    "data_table.row_deleted": Action(S.INFO, "Data table row deleted"),
    # whole files of rows (E4.3): how many, never which
    "data_table.imported": Action(S.NOTICE, "Rows imported into a data table"),
    "data_table.exported": Action(S.NOTICE, "Data table exported"),
    # what workflows had written from responses that were erased: how many
    "data_table.rows_erased": Action(S.NOTICE, "Rows removed from a data table with the responses they came from"),
    # dashboards (E3.8); logged with their name and number of widgets only
    "dashboard.created": Action(S.INFO, "Dashboard created"),
    "dashboard.updated": Action(S.INFO, "Dashboard changed"),
    "dashboard.shared": Action(S.NOTICE, "Who a dashboard is shared with changed"),
    "dashboard.deleted": Action(S.NOTICE, "Dashboard deleted"),
    "dashboard.exported": Action(S.NOTICE, "Dashboard saved as a file"),
    "dashboard.link_created": Action(S.NOTICE, "Link to a dashboard created"),
    "dashboard.link_revoked": Action(S.NOTICE, "Link to a dashboard taken back"),
    "dashboard.schedule_created": Action(S.NOTICE, "Dashboard scheduled to be sent"),
    "dashboard.schedule_updated": Action(S.NOTICE, "Schedule of a dashboard changed"),
    "dashboard.schedule_deleted": Action(S.INFO, "Schedule of a dashboard deleted"),
    "dashboard.schedule_stopped": Action(S.NOTICE, "Schedule of a dashboard stopped: who set it may not share it any more"),
    "calculated_measure.created": Action(S.INFO, "Calculated measure created"),
    "calculated_measure.updated": Action(S.INFO, "Calculated measure changed"),
    "calculated_measure.deleted": Action(S.NOTICE, "Calculated measure deleted"),
    # data from outside (E4.6): never where it comes from, nor its rows
    "dataset.created": Action(S.NOTICE, "Dataset created"),
    "dataset.updated": Action(S.NOTICE, "Dataset changed"),
    "dataset.refreshed": Action(S.INFO, "Dataset read again"),
    "dataset.deleted": Action(S.WARNING, "Dataset deleted"),
    "saved_query.created": Action(S.INFO, "Chart query saved"),
    "saved_query.deleted": Action(S.INFO, "Saved chart query deleted"),
    "customer.created": Action(S.INFO, "Customer added"),
    "customer.updated": Action(S.INFO, "Customer changed"),
    "customer.deleted": Action(S.NOTICE, "Customer removed"),
    # an Excel import of employees, units or customers (T2.5.5, T2.5.6)
    "import.completed": Action(S.NOTICE, "Spreadsheet imported"),
    "organisation.created": Action(S.NOTICE, "Organisation created"),
    "organisation.updated": Action(S.NOTICE, "Organisation changed"),
    "organisation.deleted": Action(S.CRITICAL, "Organisation deleted"),
    # the platform's plan catalogue (no organisation); an organisation's own
    # subscription_end / plan changes are in "organisation.updated"
    "subscription_plan.created": Action(S.NOTICE, "Subscription plan created"),
    "subscription_plan.updated": Action(S.NOTICE, "Subscription plan changed"),
    "subscription_plan.deleted": Action(S.NOTICE, "Subscription plan deleted"),
    "organisation.sign_in_settings_changed": Action(S.WARNING, "Sign-in settings changed"),
    # data retention (T2.10.24). These entries are never removed by it: they
    # are the legal record that data was deleted or handed over
    "organisation.slack_changed": Action(S.WARNING, "Slack webhook changed"),
    "organisation.teams_changed": Action(S.WARNING, "Teams webhook changed"),
    "organisation.retention_changed": Action(S.WARNING, "Data retention settings changed"),
    "organisation.calendar_changed": Action(S.NOTICE, "Business calendar changed"),
    "retention.applied": Action(S.NOTICE, "Old responses deleted or anonymised"),
    "customer.exported": Action(S.NOTICE, "Customer's data exported"),
    "customer.erased": Action(S.WARNING, "Customer's data erased"),
    # --- forms -----------------------------------------------------------------
    "form.created": Action(S.INFO, "Form created"),
    "form.updated": Action(S.INFO, "Form settings changed"),
    "form.deleted": Action(S.WARNING, "Form deleted"),
    "form.activated": Action(S.NOTICE, "Form turned on"),
    "form.deactivated": Action(S.NOTICE, "Form turned off"),
    "form.published": Action(S.NOTICE, "Form published"),
    "form.answer_key_changed": Action(S.WARNING, "Answer key changed"),
    "form.version_restored": Action(S.INFO, "Old version restored as draft"),
    # older versions given the current answer key, and every response regraded (T2.4.7)
    "form.regraded": Action(S.WARNING, "Responses regraded"),
    # which charts its results show (T4.8.2)
    "form.charts_chosen": Action(S.INFO, "Charts of the results chosen"),
    "form.public_link_rotated": Action(S.NOTICE, "Public link replaced"),
    "form.public_link_revoked": Action(S.NOTICE, "Public link turned off"),
    "form.results_revealed": Action(S.NOTICE, "Results revealed to respondents"),
    # a signed link with hidden values (who or which branch a response is about)
    "form.prefill_link_created": Action(S.NOTICE, "Prefilled link created"),
    # customers asked to answer a form through personal links (T2.5.7)
    "form.customers_assigned": Action(S.INFO, "Form assigned to customers"),
    "form.customer_assignment_removed": Action(S.INFO, "Customer's form assignment removed"),
    # customers emailed their personal links (T2.6.2)
    "form.invitations_sent": Action(S.NOTICE, "Invitations emailed"),
    # responses, with respondents' details, saved to a file (T2.7.5)
    "form.results_exported": Action(S.NOTICE, "Responses exported"),
    # --- submissions -----------------------------------------------------------
    "submission.edited": Action(S.INFO, "Response changed after submitting"),
    "submission.score_changed": Action(S.WARNING, "Score changed by a regrade"),
    "submission.graded": Action(S.INFO, "Response graded by hand"),
    "submission.score_overridden": Action(S.WARNING, "Score overridden by hand"),
    "submission.review_changed": Action(S.INFO, "Response review changed"),
    # --- the audit log itself --------------------------------------------------
    # the filters used, never what was in the file (E4.4)
    "audit.exported": Action(S.NOTICE, "Audit log exported"),
    # the nightly check of a workflow's history found it altered: ids only
    "audit.tampering_found": Action(S.CRITICAL, "Audit log changed outside the app"),
    "audit.purged": Action(S.INFO, "Old audit entries removed"),
}


@dataclass(frozen=True)
class Tracked:
    """A model with a change log.

    fields:   attributes whose changes are recorded (old and new value).
    hidden:   tracked, but only *that* they changed is recorded, never the
              values: personal data (names, emails, phones) and secrets.
    sets:     list attributes recorded as what was added and removed, not as
              two whole lists (much smaller for long lists).
    escalate: a change to one of these attributes raises the event's
              severity to at least the one given.

    Ids of other records (role_id, unit_id...) are stored as ids; the audit
    screen shows their current names (see service.REFS).
    """

    entity_type: str
    fields: tuple[str, ...]
    hidden: frozenset[str] = frozenset()
    sets: frozenset[str] = frozenset()
    escalate: dict[str, Severity] = field(default_factory=dict)
    organisation_attr: Optional[str] = "organisation_id"
    # the record's name in "created"/"deleted" entries; never personal data
    title_attr: Optional[str] = None


# keyed by model class name, so this file imports no models
TRACKED: dict[str, Tracked] = {
    "Role": Tracked("role", fields=("name", "is_system"), title_attr="name"),
    "Employee": Tracked(
        "employee",
        fields=(
            "first_name", "last_name", "email", "username", "phone", "dob", "gender", "external_id",
            "password", "role_id", "unit_id", "manager_id", "assigned_units", "is_active", "is_platform_admin",
        ),
        hidden=frozenset({
            "first_name", "last_name", "email", "username", "phone", "dob", "gender", "external_id",
            "password",
        }),
        sets=frozenset({"assigned_units"}),
        escalate={"role_id": S.WARNING, "is_active": S.NOTICE, "is_platform_admin": S.CRITICAL},
    ),
    "Unit": Tracked(
        "unit",
        fields=(
            "name", "type", "parent_unit_id", "head_employee_id", "is_active", "external_id", "contact_info",
            "latitude", "longitude",
        ),
        # a branch's contact details may be a person's phone or email
        hidden=frozenset({"contact_info"}),
        escalate={"parent_unit_id": S.NOTICE},
        title_attr="name",
    ),
    # an employee assigned to a unit; its organisation is its unit's
    "Assignment": Tracked("assignment", fields=("user_id", "unit_id", "description")),
    # every field is personal data: only which ones changed is recorded
    "Customer": Tracked(
        "customer",
        fields=("first_name", "last_name", "email", "phone", "external_id"),
        hidden=frozenset({"first_name", "last_name", "email", "phone", "external_id"}),
    ),
    "Organisation": Tracked(
        "organisation",
        fields=("name", "industry", "logo_file_id", "branding", "contact_info", "subscription_plan_id",
                "subscription_end", "retention_days", "retention_action"),
        hidden=frozenset({"contact_info"}),
        organisation_attr="id",
        title_attr="name",
        # renewing or ending a subscription is a billing decision worth noticing
        escalate={"subscription_end": S.WARNING, "subscription_plan_id": S.WARNING},
    ),
    "SubscriptionPlan": Tracked(
        "subscription_plan", fields=("name", "benefits"), organisation_attr=None, title_attr="name",
    ),
    # an organisation's answer list for picker questions (T2.10.10)
    # items are logged as codes added and removed (lookup_lists.service), not
    # as the whole list, which may hold 2000 of them
    "LookupList": Tracked("lookup_list", fields=("name",), title_attr="name"),
    # a kiosk tablet (T2.10.18); its code and token hashes are never logged
    "Kiosk": Tracked(
        "kiosk", fields=("name", "form_id", "unit_id", "reset_seconds", "idle_seconds", "is_active"),
        title_attr="name",
    ),
    # a connection to an outside system (T2.10.20); the login is personal data
    # and the credential is not tracked at all
    "Connection": Tracked(
        "connector", fields=("name", "provider", "base_url", "enabled", "form_ids", "config"),
        hidden=frozenset({"config"}), sets=frozenset({"form_ids"}), title_attr="name",
    ),
    # a workflow (E3.3); that its document changed is recorded by the service
    "Workflow": Tracked("workflow", fields=("name", "description"), title_attr="name"),
    # a data table (T3.4.5); its columns and access are recorded by the service
    "DataTable": Tracked("data_table", fields=("name", "description"), title_attr="name"),
    # a dashboard (E3.8): that its charts changed is recorded by the service,
    # never what they ask
    "Dashboard": Tracked("dashboard", fields=("name",), title_attr="name"),
    "Dataset": Tracked(
        "dataset", fields=("name", "kind", "role_ids"), sets=frozenset({"role_ids"}), title_attr="name",
    ),
    # a calculated measure (T4.7.1): never what it asks
    "CalculatedMeasure": Tracked("calculated_measure", fields=("name",), title_attr="name"),
    "SavedQuery": Tracked("saved_query", fields=("name",), title_attr="name"),
    "Form": Tracked(
        "form",
        fields=(
            "name", "description", "type", "is_active", "is_archived", "submitter_type",
            "assigned_to_units", "settings",
        ),
        sets=frozenset({"submitter_type", "assigned_to_units"}),
        escalate={"type": S.NOTICE},
        title_attr="name",
    ),
}


def action(name: str) -> Action:
    try:
        return ACTIONS[name]
    except KeyError:
        raise ValueError(f"unknown audit action {name!r}: add it to modules/audit/catalogue.py") from None


def tracked_for(obj: object) -> Tracked:
    spec = TRACKED.get(type(obj).__name__)
    if spec is None:
        raise ValueError(f"{type(obj).__name__} has no change log: add it to TRACKED")
    return spec


ENTITY_TYPES = sorted({t.entity_type for t in TRACKED.values()} | {"submission", "permission", "custom_domain", "workflow_instance"})
