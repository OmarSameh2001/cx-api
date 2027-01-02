"""A walk through a workflow that changes nothing (E4.4): which steps a response
with these answers would take, whom they would ask, and where it would stop.

It makes the engine's decisions with the engine's own functions: conditions.choose,
steps.take, approvals.seats_of, tables.fitted and the rest. What it doesn't run
is an executor that writes: what people and other workflows decide is assumed
(`decisions`), and a row that a step would write is kept in memory for the
steps after it. Nothing is locked, sent or logged, and the session must be as
it was at the end (_unchanged).

Whoever edits a draft can write any id in it, and choose the answers. So the
walk never uses what the caller couldn't look up themselves: a person, a unit, a
table or a form they can't find is flagged "lookup_hidden", and reads the same
whether it exists or not. Somebody found by way of a person the caller may
look up, such as their manager, is counted and not named.

The response is taken to be on time, a first attempt and without hidden fields:
a step whose rules read any of that is flagged "response_assumed".

Not part of it: delegations (who is away is not told here), reminders, and the
answers of a form step, which nobody has given: rules read them as null.
"""

from collections import defaultdict
from contextlib import contextmanager
from functools import cached_property
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Optional

from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session

from common import i18n
from common.errors import AppError
from common.services.rules import RuleTimeout, ensure_time, time_limit, truthy
from modules.auth.dto import EmployeePrincipal
from modules.calendars import service as calendars_service
from modules.data_tables import repository as data_tables_repository
from modules.data_tables import service as data_tables_service
from modules.data_tables.model import DataTable
from modules.employees import repository as employees_repository
from modules.forms import access as form_access
from modules.forms import behaviour, dry_run
from modules.forms import logic as form_logic
from modules.forms import repository as forms_repository
from modules.forms import service as forms_service
from modules.forms.dto import DryRunRequest
from modules.shared.lookup import scope
from modules.submissions.answer_rules import validate_answer_values
from modules.units import repository as units_repository

from . import approvals, conditions, context, people, repository, sub_workflows, tables, waits
from .checks import WORKFLOW_TEMPLATES
from .document import WorkflowDocument, output_ports
from .dto import (
    FormProblem, SimulatedForm, SimulatedPerson, SimulatedStep, SimulationRead, SimulationRequest, StoppedRead,
)
from .steps import Step, StepFailed, take

# The engine bounds a loop by its edges' max_passes. An unsaved draft can lack
# those, and a response that is sent back starts counting anew
MAX_STEPS = 300
# those can be 300 times the largest rules a document holds: a request has this
# long for them, once the form has been read
MAX_SECONDS = 2.0
OUTCOMES = ("completed", "approved", "rejected")
# rows that only the walk knows get ids from here on
_NEW_ROWS = 2_000_000_000


class Halt(Exception):
    """The walk ends for a reason the engine has no code for."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@contextmanager
def _unchanged(db: Session) -> Iterator[None]:
    """Fails if what runs in it would write, and undoes what it did."""
    def check(*_: Any) -> None:
        if db.new or db.dirty or db.deleted:
            raise RuntimeError("a simulation must not change anything")

    event.listen(db, "before_flush", check)
    try:
        check()
        yield
        check()
    finally:
        event.remove(db, "before_flush", check)
        db.rollback()


class _SimulatedStep(Step):
    """A step that reads what the walk knows instead of a saved instance."""

    def __init__(self, walk: "_Walk", node: Any, entry: SimulatedStep):
        super().__init__(walk.db, walk.instance, node)
        self.walk, self.entry = walk, entry

    @cached_property
    def submission(self) -> Any:
        return self.walk.submission

    @cached_property
    def data(self) -> dict[str, Any]:
        return {**self.walk.data, "fields": self.instance.fields, "decisions": self.instance.decisions}

    @cached_property
    def form_submissions(self) -> dict[str, Any]:
        return {}

    @cached_property
    def table_rows(self) -> dict[str, Any]:
        return self.walk.kept

    @cached_property
    def calendar(self) -> Any:
        return self.walk.calendar

    def flag(self, flag: str) -> None:
        if flag not in self.entry.flags:
            self.entry.flags.append(flag)

    def _row(self, at: tuple[int, int]) -> Optional[dict[str, Any]]:
        return self.walk.written[at] if at in self.walk.written else super()._row(at)

    def row_of(self, ref: context.Ref) -> Optional[tuple[int, int]]:
        at = super().row_of(ref)
        if at is not None and self.walk.table(at[0]) is None:  # a link into a table that isn't theirs
            self.flag("lookup_hidden")
            return None
        return at

    def data_for(self, *rules: Any) -> dict[str, Any]:
        for path in (path for rule in rules for path in context.paths(rule)):
            ref = context.parse_ref(path) if path is not None else None
            if ref is not None and self.walk.hides(ref):
                self.flag("lookup_hidden")
            if ref is not None and (ref.root == "hidden" or (ref.root == "submission" and ref.name != "score")):
                self.flag("response_assumed")
        return super().data_for(*rules)


class _Walk:
    def __init__(
        self, db: Session, document: WorkflowDocument, request: SimulationRequest, employee: EmployeePrincipal, locale: str,
    ):
        self.db, self.document, self.request, self.employee, self.locale = db, document, request, employee, locale
        self.organisation_id = employee.organisation_id
        self.nodes = {n.id: n for n in document.nodes}
        self.steps: list[SimulatedStep] = []
        self.problems: list[FormProblem] = []
        self.score: Optional[float] = request.score
        self.visits: dict[str, int] = defaultdict(int)
        self._tables: dict[int, Optional[DataTable]] = {}
        self._found: dict[str, people.Found] = {}
        self._names: dict[int, Optional[str]] = {}
        self._unnamed = 0
        # a role and a manager are on the employee's page, not in the lookup
        self.sees_posts = employee.is_admin or "employees:read" in employee.permissions
        self._restart({}, {})
        # the rows that steps would have written, and which of them each step made
        self.written: dict[tuple[int, int], dict[str, Any]] = {}
        self.made: dict[str, tuple[int, int]] = {}

    def _restart(self, fields: dict[str, Any], passes: dict[str, int]) -> None:
        self.passes = passes
        self.instance = SimpleNamespace(
            id=None, organisation_id=self.organisation_id, submission_id=None, parent_id=None, fields=fields,
            decisions={},
        )
        self.kept: dict[str, Any] = {}  # the row each table step has now
        self.hidden_rows: set[str] = set()  # the steps whose table the caller can't read
        self.hidden_deciders: set[str] = set()

    # --- what the caller may look up -------------------------------------------------

    def name(self, employee_id: int) -> Optional[str]:
        """None: not somebody they may find, or nobody."""
        if employee_id not in self._names:
            self._learn([employee_id])
        return self._names[employee_id]

    def _learn(self, ids: list[int]) -> None:
        unknown = [i for i in ids if i not in self._names]
        found = employees_repository.names_in_organisation(
            self.db, unknown, self.organisation_id, unit_ids=scope.employee_units(self.employee)
        ) if unknown else {}
        self._names |= {i: found.get(i) for i in unknown}

    def _sees_unit(self, unit_id: int) -> bool:
        return bool(units_repository.names_in_organisation(
            self.db, [unit_id], self.organisation_id, within=scope.visible_units(self.employee)
        ))

    def table(self, table_id: int) -> Optional[DataTable]:
        if table_id not in self._tables:
            found = data_tables_repository.get_table(self.db, table_id, self.organisation_id)
            readable = found is not None and data_tables_service.may_reach(found, self.employee)
            self._tables[table_id] = found if readable else None
        return self._tables[table_id]

    def _form(self, form_id: Optional[int]) -> Any:
        form = forms_repository.get_form(self.db, form_id) if form_id is not None else None
        if form is None or form.organisation_id != self.organisation_id:
            return None
        return form if form_access.can_read_form(self.employee, form) else None

    def hides(self, ref: context.Ref) -> bool:
        """This path reads something the caller can't look up, and gives null."""
        if ref.root == "rows":
            return ref.name in self.hidden_rows
        if ref.root == "decisions":
            return ref.path.endswith(".by") and ref.name in self.hidden_deciders
        if ref.root == "requester" and ref.path.endswith(".role"):
            return self.requester is not None and not self.sees_posts
        return ref.root == "unit" and ref.name != "id" and self.unit_hidden

    # --- the response ----------------------------------------------------------------

    def prepare(self) -> None:
        """Who it is from and about. Somebody they can't look up is a 404."""
        requester_id, unit_id = self.request.requester_id, self.request.unit_id
        self.requester = None
        if requester_id is not None:
            if self.name(requester_id) is None:
                raise AppError(404, "employees.not_found")
            self.requester = employees_repository.get_employee(self.db, requester_id)
        self.subject = None
        if self.request.subject_id is not None:
            if self.name(self.request.subject_id) is None:
                raise AppError(404, "employees.not_found")
            self.subject = employees_repository.get_employee(self.db, self.request.subject_id)
        if unit_id is not None and not self._sees_unit(unit_id):
            raise AppError(404, "units.not_found")

    def read_response(self, form_id: Optional[int], step: _SimulatedStep) -> None:
        """The answers as a submit would keep them, and what rules read."""
        form = self._form(form_id)
        self.form = form
        if form is not None:
            view = forms_service.published(form)
            if view is None:
                raise AppError(409, "forms.dry_run_unpublished")
            kept = self._try(form, view) if form_access.can_see_answers(self.employee, form) else self._read(view)
            if not form_access.can_see_answers(self.employee, form):
                step.flag("lookup_hidden")  # what it scores
            if form_logic.hidden_refs(view):
                step.flag("response_assumed")  # which questions are shown, so which answers count
            self.submission = SimpleNamespace(form=form, form_version=None, form_id=form_id, answers=kept)
        else:
            if form_id is not None:
                step.flag("lookup_hidden")
            # no question is known, so an answer is taken as it was sent
            kept = {k: v for k, v in self.request.answers.items() if _is_plain(v)}
            bare = SimpleNamespace(
                current_version=None, fields=[SimpleNamespace(id=k, key=k, config=None) for k in kept]
            )
            self.submission = SimpleNamespace(form=bare, form_version=None, form_id=form_id, answers=kept)
        answers = kept if form is None else context.read_answers(view.fields, kept)

        who = self.requester if form is None or not behaviour.is_anonymous(form) else None
        about = self.request.unit_id
        if about is None and self.subject is not None:
            about = self.subject.unit_id
        unit_id = about if about is not None or who is None else who.unit_id
        unit = units_repository.get_unit(self.db, unit_id) if unit_id is not None else None
        self.unit_hidden = unit is not None and not self._sees_unit(unit_id)
        shown = unit is not None and not self.unit_hidden
        self.calendar = calendars_service.for_unit(self.db, self.organisation_id, unit_id if shown else None)
        # the same as context.build of a response that is saved
        self.data = {
            "q": answers, "hidden": {},
            "submission": {"id": None, "score": self.score, "status": "submitted", "attempt_number": 1},
            "requester": {
                "id": who.id if who else None, "unit": who.unit_id if who else None, "role": who.role_id if who and self.sees_posts else None,
            },
            "subject": {"id": self.subject.id if self.subject else None, "unit": about},
            "unit": {
                "id": unit_id, "name": unit.name if shown else None, "type": unit.type if shown else None,
            },
            "fields": {}, "decisions": {}, "calendar": calendars_service.rule_data(self.calendar),
        }

    def _try(self, form: Any, view: Any) -> dict[str, Any]:
        """The answers a submit would keep, by question id. One it would refuse
        is a problem, and no answer."""
        who = self.requester
        respondent = {"unit": who.unit_id, "role": who.role_id if self.sees_posts else None} if who is not None else {}
        tried = dry_run.dry_run(
            self.db, form.id, DryRunRequest(answers=self.request.answers, respondent=respondent), self.employee,
            locale=self.locale,
        )
        self.problems = [
            FormProblem(field=p.key or (str(p.field_id) if p.field_id is not None else ""), message=p.detail)
            for p in tried.problems
        ]
        if self.score is None and tried.score is not None and not tried.score.get("pending"):
            self.score = tried.score["total"]
        refused = {str(p.field_id) for p in tried.problems}
        return {k: v for k, v in tried.answers.items() if k not in refused}

    def _read(self, view: Any) -> dict[str, Any]:
        """For who may read the form and not its answer key."""
        answers, _ = dry_run._by_id(view, self.request.answers)
        kept = {}
        for question_id, value in answers.items():
            try:
                validate_answer_values(view, {question_id: value})
            except HTTPException:
                continue
            kept[question_id] = value
        return kept

    # --- people ------------------------------------------------------------------------

    def _look_up(self, rule: Any, step: _SimulatedStep) -> people.Found:
        """people.find, but for a person or a unit in the rule that the caller
        can't look up. Somebody is taken to be there, as a number that is nobody's."""
        unit_id = None
        if rule.kind in ("unit_head", "role"):
            unit_id = rule.unit_id if rule.unit_id is not None else self.data[rule.of]["unit"]
        key = rule.model_dump_json()
        if key not in self._found:
            unseen = (
                rule.kind == "employee" and rule.employee_id is not None and self.name(rule.employee_id) is None
            ) or (unit_id is not None and not self._sees_unit(unit_id))
            self._found[key] = (
                people.Found([self._nobody()]) if unseen
                else people.find(self.db, rule, self.data, organisation_id=self.organisation_id)
            )
        found = self._found[key]
        if not self.sees_posts and rule.kind not in ("employee", "requester"):
            found = self._untold(rule, found)
        if any(i < 0 for i in found.employees):
            step.flag("lookup_hidden")
        return found

    def _nobody(self) -> int:
        """A number in place of somebody, that is nobody's."""
        self._unnamed += 1
        return -self._unnamed

    def _untold(self, rule: Any, found: people.Found) -> people.Found:
        """Only how many they are. The requester, the subject and those the
        document names are the caller's to choose, and left out of who is
        asked: with their ids, trying one after another would tell who has the
        role or is the head. Nor is it told that somebody has no manager."""
        if rule.kind == "manager" and found.reason in ("no_manager", "inactive"):
            return people.Found([self._nobody()])
        return people.Found([self._nobody() for _ in found.employees], found.reason)

    def _told(self, found: list[tuple[Any, list[int]]]) -> set[int]:
        """Those who may be named. Without employees:read only who the rule or
        the caller names: the others would say who has a role or manages whom."""
        return {i for rule, ids in found if self.sees_posts or rule.kind in ("employee", "requester") for i in ids}

    def _show(self, step: _SimulatedStep, found: list[tuple[Any, list[int]]]) -> list[int]:
        """Names those the caller may look up, and counts the others."""
        ids, told = [i for _, some in found for i in some], self._told(found)
        ids = list(dict.fromkeys(ids))
        self._learn([i for i in ids if i > 0])
        named = [i for i in ids if i in told and self._names.get(i) is not None]
        step.entry.people = [SimulatedPerson(id=i, name=self._names[i]) for i in named]
        step.entry.hidden_people = len(ids) - len(named)
        return ids

    def _ask(self, step: _SimulatedStep, rules: list[Any], mode: str, *, code: str, approval: bool = False) -> Optional[int]:
        """Whom it would ask. Returns one of them, who is taken to decide."""
        excluded = self.data["requester"]["id"] if approval else None
        subject = self.data["subject"]["id"]
        found: list[tuple[Any, people.Found]] = []

        def find(rule: Any) -> people.Found:
            found.append((rule, self._look_up(rule, step)))
            return found[-1][1]

        try:
            approvals.seats_of(find, rules, mode, excluded=excluded, subject=subject, code=code)
            if step.node.config.deadline is not None:
                approvals._times(step, step.node.config.deadline, approvals._now())
        except StepFailed as exc:
            if exc.code == code:
                step.flag("no_approver")
            raise
        finally:
            if excluded is not None and excluded in self._told([(r, f.employees) for r, f in found]):
                step.flag("requester_excluded")
            able = [(r, approvals.able(f, r, excluded=excluded, subject=subject)) for r, f in found]
            asked = self._show(step, able)
        by = asked[0]
        if self._names.get(by) is None or by not in self._told(able):
            self.hidden_deciders.add(step.node.id)
            return None
        return by

    # --- steps -------------------------------------------------------------------------
    # each returns the port it leaves by

    def _assumed(self, step: _SimulatedStep, default: str) -> str:
        """What the caller says comes of it, this time."""
        step.entry.status = "assumed"
        given = self.request.decisions.get(step.node.id)
        visit = self.visits[step.node.id]
        self.visits[step.node.id] += 1
        return given[min(visit, len(given) - 1)] if given else default

    def _decide(self, step: _SimulatedStep, outcome: str, by: Optional[int] = None) -> None:
        self.instance.decisions = {**self.instance.decisions, step.node.id: {
            "outcome": outcome, "by": by, "comment": None, "at": approvals._now().isoformat(),
        }}

    def condition(self, step: _SimulatedStep) -> str:
        branches = step.node.config.branches
        data = step.data_for(*(b.when for b in branches))
        try:
            choice = conditions.choose(step.node, data)
        except RuleTimeout:
            raise
        except Exception:
            raise StepFailed("rule_failed") from None
        if choice.branch_index is not None:
            step.entry.detail = branches[choice.branch_index].label or None
        return choice.port

    def approval(self, step: _SimulatedStep) -> str:
        config = step.node.config
        by = self._ask(step, config.approvers, config.mode, code="no_approver", approval=True)
        outcome = self._assumed(step, "approved")
        if outcome != "approved" and config.on_reject == "return":
            requester = self.data["requester"]["id"]
            if requester is None or not employees_repository.active_ids_in_organisation(
                self.db, [requester], self.organisation_id
            ):
                raise StepFailed("requester_unavailable")
            return "returned"
        self._decide(step, outcome, by)
        return outcome

    def task(self, step: _SimulatedStep) -> str:
        by = self._ask(step, step.node.config.assignees, "any", code="no_assignee")
        self._assumed(step, "next")
        self._decide(step, "done", by)
        return "next"

    def form_step(self, step: _SimulatedStep) -> str:
        config = step.node.config
        form = self._form(config.form_id)
        if form is None and config.form_id is not None:
            step.flag("lookup_hidden")
        else:
            about = self.form
            # without the response's form nothing is said of that one
            if form is not None and not approvals.may_tie(
                form, about, requester_id=self.data["requester"]["id"] if about is not None else None
            ):
                raise StepFailed("form_anonymous")
            if form is None or form.is_archived or form.current_version is None or not approvals.can_be_answered(form):
                raise StepFailed("form_unavailable")
        by = self._ask(step, [config.assignee] if config.assignee is not None else [], "any", code="no_assignee")
        self._assumed(step, "next")
        self._decide(step, "done", by)
        return "next"

    def wait(self, step: _SimulatedStep) -> str:
        waits._until(step)  # only whether it can be worked out
        return self._assumed(step, "next")

    def sub_workflow(self, step: _SimulatedStep) -> str:
        config = step.node.config
        if config.workflow_id is not None and not (self.employee.is_admin or "workflows:read" in self.employee.permissions):
            step.flag("lookup_hidden")
        else:
            if config.workflow_id is None:
                raise StepFailed("workflow_not_live")
            sub_workflows.startable(
                self.db, config.workflow_id, self.organisation_id, form_id=self.submission.form_id
            )
            names = repository.names_in_organisation(self.db, [config.workflow_id], self.organisation_id)
            step.entry.detail = names.get(config.workflow_id)
        for rule in config.inputs.values():
            step.value(rule)
        outcome = self._assumed(step, "next")
        self._decide(step, "completed" if outcome == "next" else outcome)
        return "next"

    def notify(self, step: _SimulatedStep) -> str:
        config = step.node.config
        if config.template not in WORKFLOW_TEMPLATES:
            raise StepFailed("template_unknown")
        step.flag("not_sent")
        about = self.data["subject"]["id"]  # not told, unless named on purpose (people.resolve_all)
        if self._show(step, [
            (rule, [i for i in self._look_up(rule, step).employees if i != about or rule.kind in ("employee", "requester")])
            for rule in config.recipients
        ]):
            for rule in config.params.values():
                step.value(rule)
        return "next"

    def action(self, step: _SimulatedStep) -> str:
        run = step.node.config.run
        if run is None:
            raise StepFailed("action_unknown")
        if run.action != "table.find_row":
            step.flag("not_written")
        if run.action == "submission.set_review_status":
            if run.status is None:
                raise StepFailed("status_missing")
            return "next"
        if run.table_id is None:
            raise StepFailed("table_missing")
        self.kept.pop(step.node.id, None)
        table = self.table(run.table_id)
        if table is None:
            self.hidden_rows.add(step.node.id)
            step.flag("lookup_hidden")
            return "next"
        at, result = self._act(step, table, run)
        if at is not None:
            self.kept[step.node.id] = SimpleNamespace(table_id=at[0], row_id=at[1])
        step.entry.detail = i18n.t(f"workflows.simulate_row_{result}", self.locale)
        return "next"

    # --- data tables (tables.py) -----------------------------------------------------------

    def _act(self, step: _SimulatedStep, table: DataTable, run: Any) -> tuple[Optional[tuple[int, int]], str]:
        """The row the step ends up with, and what it would do."""
        kind, added = run.action, {}
        made = self.made.get(step.node.id)
        at = made if made is not None and made[0] == table.id else None
        if kind != "table.insert_row":
            column = run.match.column
            if column is None:
                raise StepFailed("column_missing", {"table_id": table.id})
            value = tables.fitted(step, table, column, run.match.value)
            if kind == "table.upsert_row" and (value is None or column == "id"):
                raise tables._failed("row_value_missing", table, column)
            matching = self._matching(table, column, value)
            if kind == "table.find_row":
                return matching, "found" if matching is not None else "none"
            if matching is None and kind == "table.update_row":
                return None, "none"
            if matching is None:
                added = {column: value}
            else:
                at = matching
        filled = {**added, **{key: tables.fitted(step, table, key, rule) for key, rule in run.values.items()}}
        before = step._row(at) if at is not None else None
        data = tables.merged(table, before, filled)
        self._check_links(step, table, before or {}, data)
        result = "created" if at is None else "updated"
        if at is None:
            at = self.made[step.node.id] = (table.id, _NEW_ROWS + len(self.written))
        self.written[at] = data
        return at, result

    def _matching(self, table: DataTable, column: str, value: Any) -> Optional[tuple[int, int]]:
        if value is None:
            return None
        written = {at: data for at, data in self.written.items() if at[0] == table.id}
        rows = data_tables_repository.rows_with(
            self.db, table.id, self.organisation_id, column, [value], limit=2 + len(written)
        )
        found = [(table.id, r.id) for r in rows if (table.id, r.id) not in written]
        found += [at for at, data in written.items() if (at[1] if column == "id" else data.get(column)) == value]
        if len(found) > 1:
            raise tables._failed("row_ambiguous", table, column)
        return found[0] if found else None

    def _check_links(self, step: _SimulatedStep, table: DataTable, before: dict[str, Any], after: dict[str, Any]) -> None:
        for column in table.definition["columns"]:
            key = column["key"]
            if column["type"] != "link" or key not in after or after[key] == before.get(key):
                continue
            target, row_id = column["table_id"], after[key]
            if self.table(target) is None:
                step.flag("lookup_hidden")
            elif (target, row_id) not in self.written and not data_tables_repository.existing_rows(
                self.db, target, self.organisation_id, [row_id], hold=False
            ):
                raise tables._failed("row_link_missing", table, key)

    # --- the walk ------------------------------------------------------------------------

    def _enter(self, node: Any) -> _SimulatedStep:
        entry = SimulatedStep(n=len(self.steps) + 1, node_id=node.id, type=node.type, title=node.name)
        self.steps.append(entry)
        return _SimulatedStep(self, node, entry)

    def _start(self, step: _SimulatedStep) -> Any:
        """The node after the trigger. The fields are worked out with what the
        response says, and nothing decided yet."""
        self._restart({}, {})
        step.__dict__.pop("data", None)
        fields = {name: step.value(rule) for name, rule in step.node.config.fields.items()}
        edge, passes = take(self.document, step.node.id, "next", {})
        self._restart(fields, passes)
        return self.nodes[edge.target]

    def run(self) -> tuple[Optional[str], Optional[str]]:
        """The outcome, or the code of why it stopped."""
        trigger = next((n for n in self.document.nodes if n.type == "trigger"), None)
        if trigger is None:
            return None, "workflows.simulate_no_trigger"
        execute: dict[str, Callable[[_SimulatedStep], str]] = {
            "condition": self.condition, "approval": self.approval, "task": self.task, "form": self.form_step,
            "wait": self.wait, "sub_workflow": self.sub_workflow, "notify": self.notify, "action": self.action,
        }
        step = first = self._enter(trigger)
        try:
            self.read_response(trigger.config.form_id, step)
            with time_limit(MAX_SECONDS):
                if trigger.config.filter is not None and not truthy(step.value(trigger.config.filter)):
                    raise Halt("workflows.simulate_filter")
                node = self._start(first)
                step.entry.port = "next"
                while True:
                    if len(self.steps) >= MAX_STEPS:
                        return None, "workflows.simulate_too_long"
                    ensure_time()
                    step = self._enter(node)
                    if node.type == "end":
                        return node.config.outcome, None
                    if node.type not in execute:  # an edge can lead to a trigger in a draft
                        raise StepFailed("node_not_supported")
                    port = execute[node.type](step)
                    if port == "returned":
                        node = self._start(first)
                    else:
                        edge, self.passes = take(self.document, node.id, port, self.passes)
                        node = self.nodes[edge.target]
                    step.entry.port = port
        except StepFailed as exc:
            step.entry.status = "stopped"
            return None, f"workflow_errors.{exc.code}"
        except RuleTimeout:
            step.entry.status = "stopped"
            return None, "workflows.simulate_too_slow"
        except Halt as exc:
            step.entry.status = "stopped"
            return None, exc.code


def _is_plain(value: Any) -> bool:
    return not isinstance(value, dict) and not (isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value))


def _allowed(node: Any) -> Optional[list[str]]:
    """What may be assumed of a node; None: nothing is."""
    if node.type == "approval":
        return ["approved", "rejected", *(["returned"] if node.config.on_reject == "return" else [])]
    if node.type in ("task", "form"):
        return ["next", "done"]
    if node.type == "sub_workflow":
        return ["next", *OUTCOMES]
    return output_ports(node) if node.type == "wait" else None


def _ensure_possible(document: WorkflowDocument, decisions: dict[str, list[str]]) -> None:
    for node in document.nodes:
        allowed = _allowed(node)
        for port in decisions.get(node.id, ()) if allowed is not None else ():
            if port not in allowed:
                raise AppError(422, "workflows.simulate_decision", node=node.name or node.id, allowed=", ".join(allowed))


def simulate(
    db: Session, document: WorkflowDocument, request: SimulationRequest, employee: EmployeePrincipal, locale: str
) -> SimulationRead:
    """`document` is the workflow's draft, or one that was checked like it."""
    _ensure_possible(document, request.decisions)
    with _unchanged(db):
        walk = _Walk(db, document, request, employee, locale)
        walk.prepare()
        outcome, code = walk.run()
        return SimulationRead(
            steps=walk.steps, outcome=outcome, score=walk.score, form=SimulatedForm(problems=walk.problems),
            stopped=StoppedRead(code=code.partition(".")[2], message=i18n.t(code, locale)) if code is not None else None,
        )
