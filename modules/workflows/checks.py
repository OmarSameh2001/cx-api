"""What stops a workflow from being published (E3.3): a way through it that
leads nowhere, settings still empty, and forms, people or answers that aren't
there. document.py has already refused what is badly formed.

The walks over the graph are loops, not recursion: a chain can be as long as
the document allows.
"""

import string
from collections import Counter, defaultdict
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Iterable, Iterator, Optional

from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal
from modules.data_tables import repository as data_tables_repository
from modules.data_tables import service as data_tables_service
from modules.data_tables.model import DataTable
from modules.employees import repository as employees_repository
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.dto import DISPLAY_TYPES, GRID_TYPES, is_scored
from modules.notifications import templates
from modules.roles import repository as roles_repository
from modules.units import repository as units_repository

from . import context, repository, table_use
from .document import MAX_DEPTH, MAX_STARTED, TABLE_ACTIONS, Edge, WorkflowDocument, output_ports

# the messages a notify node may send. Never the security, password or link
# ones: sent on purpose, those would pass for the app's own. The "workflow."
# ones neither: the engine sends them by itself (messages.py).
WORKFLOW_TEMPLATES = frozenset({"system.message"})
# what a document may hold but nothing runs yet (engine.EXECUTORS): an instance
# would fail there. Everything runs since E4.1
UNSUPPORTED: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Issue:
    code: str
    node_id: Optional[str] = None
    edge_id: Optional[str] = None
    field: Optional[str] = None  # inside the node: "config.approvers.0.role_id"
    params: dict[str, Any] = dataclass_field(default_factory=dict)


def _issue(
    name: str, node: Any = None, field: Optional[str] = None, /, *, edge: Optional[Edge] = None, **params
) -> Issue:
    return Issue(
        f"workflow_checks.{name}", node.id if node is not None else None, edge.id if edge is not None else None,
        field, params,
    )


@dataclass
class Shared:
    """What the checks of several workflows, one after another, have in common,
    so that one that many of them start is read and worked out once. For one
    organisation and one publisher."""
    live: Optional[dict[int, WorkflowDocument]] = None  # every live workflow of the organisation; None: to be read
    starts: dict[int, Counter[int]] = dataclass_field(default_factory=dict)
    needs: dict[tuple[Optional[int], int], set[str]] = dataclass_field(default_factory=dict)  # by trigger form

    def started(self, workflow_id: int, document: WorkflowDocument) -> Counter[int]:
        if workflow_id not in self.starts:
            self.starts[workflow_id] = _started(document)
        return self.starts[workflow_id]


def check(
    db: Session, document: WorkflowDocument, *, organisation_id: int, workflow_id: Optional[int],
    publisher: Optional[EmployeePrincipal] = None, shared: Optional[Shared] = None,
) -> list[Issue]:
    """Every problem found; none means it may be published. `workflow_id` is
    the workflow's own id (None before it is saved). `publisher`: who would
    publish it, as it runs without a user and must not reach a data table they
    can't (E4.3). None: what is published already, which goes on."""
    triggers = [n for n in document.nodes if n.type == "trigger"]
    form_ids = {n.config.form_id for n in document.nodes if n.type in ("trigger", "form")} - {None}
    # by id, only this organisation's published ones: all that is asked of a form in one query
    forms = forms_repository.published_snapshots(db, sorted(form_ids), organisation_id) if form_ids else {}
    trigger = triggers[0] if triggers else None
    # None: it has none, or one that isn't there, which is reported by itself
    form = forms.get(trigger.config.form_id) if trigger is not None else None
    shared = shared if shared is not None else Shared()
    live = _live_below(db, document, shared, organisation_id=organisation_id, workflow_id=workflow_id)
    tables = _tables_of(db, document, organisation_id, publisher)
    return [
        *_graph(document, triggers),
        *(issue for node in document.nodes for issue in _settings(node)),
        *_references(db, document, forms, live, tables, organisation_id=organisation_id, workflow_id=workflow_id),
        *_requester(document, form),
        *_waits(document, trigger, form),
        *_sub_workflows(
            document, live, trigger, form, workflow_id=workflow_id,
            denied=_out_of_reach(db, live, organisation_id, publisher), shared=shared,
        ),
        *_rules(document, trigger, form, forms, tables),
        *_table_steps(document, trigger, form, forms, tables),
    ]


# --- the graph --------------------------------------------------------------------


def _port_name(node: Any, port: str) -> str:
    """A branch by the name its author gave it, any other port by its id."""
    if node.type == "condition":
        return next((b.label for b in node.config.branches if b.id == port and b.label), port)
    return port


def _followed(document: WorkflowDocument) -> list[Edge]:
    """The edges an instance can follow; _graph reports the others."""
    nodes = {n.id: n for n in document.nodes}
    return [
        e for e in document.edges
        if e.port in output_ports(nodes[e.source]) and nodes[e.target].type != "trigger"
    ]


def _graph(document: WorkflowDocument, triggers: list[Any]) -> Iterator[Issue]:
    nodes = {n.id: n for n in document.nodes}
    ends = [n.id for n in document.nodes if n.type == "end"]
    if not triggers:
        yield _issue("no_trigger")
    for extra in triggers[1:]:
        yield _issue("several_triggers", extra)
    if not ends:
        yield _issue("no_end")

    used: Counter[tuple[str, str]] = Counter()
    for edge in document.edges:
        source = nodes[edge.source]
        if edge.port not in output_ports(source):
            yield _issue("unknown_port", source, edge=edge, port=edge.port)
            continue
        used[(source.id, edge.port)] += 1
        if used[(source.id, edge.port)] > 1:
            yield _issue("port_used_twice", source, edge=edge, port=_port_name(source, edge.port))
        if nodes[edge.target].type == "trigger":
            yield _issue("edge_into_trigger", nodes[edge.target], edge=edge)

    open_ended = set()
    for node in document.nodes:
        for port in output_ports(node):
            if not used[(node.id, port)]:
                open_ended.add(node.id)
                yield _issue("port_unconnected", node, port=_port_name(node, port))

    usable = _followed(document)
    forward: dict[str, list[str]] = defaultdict(list)
    back: dict[str, list[str]] = defaultdict(list)
    for edge in usable:
        forward[edge.source].append(edge.target)
        back[edge.target].append(edge.source)
    if triggers:
        reached = _reach([t.id for t in triggers], forward)
        for node in document.nodes:
            if node.id not in reached:
                yield _issue("unreachable", node)
    if ends:
        # what only leads to an unconnected port isn't named again
        finishing = _reach([*ends, *open_ended], back)
        for node in document.nodes:
            if node.id not in finishing:
                yield _issue("never_ends", node)
    for node_id in _unbounded_loops(document, usable):
        yield _issue("unbounded_loop", nodes[node_id])


def _reach(start: Iterable[str], links: dict[str, list[str]]) -> set[str]:
    seen = set(start)
    waiting = list(seen)
    while waiting:
        for other in links.get(waiting.pop(), ()):
            if other not in seen:
                seen.add(other)
                waiting.append(other)
    return seen


def _unbounded_loops(document: WorkflowDocument, edges: list[Edge]) -> Iterator[str]:
    """A node on each loop that no edge with max_passes breaks. A loop is
    looked for again without the node just named, so loops apart from each
    other are each named."""
    links: dict[str, set[str]] = {n.id: set() for n in document.nodes}
    for edge in edges:
        if edge.max_passes is None:
            links[edge.source].add(edge.target)
    order = {n.id: i for i, n in enumerate(document.nodes)}
    while True:
        # drop nodes that lead nowhere until only loops, and ways to them, are left
        while dead := [i for i, targets in links.items() if not targets]:
            for i in dead:
                del links[i]
            for targets in links.values():
                targets.difference_update(dead)
        if not links:
            return
        # every node left leads on, so walking on must come back to one
        path: dict[str, None] = {}
        at = next(iter(links))
        while at not in path:
            path[at] = None
            at = min(links[at], key=order.__getitem__)
        walked = list(path)
        named = min(walked[walked.index(at):], key=order.__getitem__)
        yield named
        del links[named]
        for targets in links.values():
            targets.discard(named)


# --- settings still empty ------------------------------------------------------------


def _people(node: Any) -> list[tuple[str, Any]]:
    """The node's people rules, each with where it is."""
    config = node.config
    name = {"approval": "approvers", "task": "assignees", "notify": "recipients"}.get(node.type)
    found = [(f"config.{name}.{i}", rule) for i, rule in enumerate(getattr(config, name))] if name else []
    if node.type == "form" and config.assignee is not None:
        found.append(("config.assignee", config.assignee))
    escalation = _escalation(node)
    if escalation is not None:
        at = "config.deadline.escalation"
        if escalation.kind == "reassign":
            found.append((f"{at}.to", escalation.to))
        else:
            found += [(f"{at}.recipients.{i}", rule) for i, rule in enumerate(escalation.recipients)]
    return found


def _escalation(node: Any) -> Any:
    deadline = getattr(node.config, "deadline", None)
    return deadline.escalation if deadline is not None else None


def _settings(node: Any) -> Iterator[Issue]:
    config = node.config
    if node.type in UNSUPPORTED:
        yield _issue("step_not_supported", node)

    def required(value: Any, code: str, field: str) -> Iterator[Issue]:
        if value is None or value == [] or value == "":
            yield _issue(code, node, f"config.{field}")

    if node.type == "trigger":
        # no events: only another workflow starts it, and it needs no form
        if config.events:
            yield from required(config.form_id, "form_missing", "form_id")
    elif node.type == "condition":
        yield from required(config.branches, "branches_missing", "branches")
        for i, branch in enumerate(config.branches):
            yield from required(branch.when, "branch_rule_missing", f"branches.{i}.when")
    elif node.type == "approval":
        yield from required(config.approvers, "approvers_missing", "approvers")
    elif node.type == "task":
        yield from required(config.assignees, "assignees_missing", "assignees")
    elif node.type == "form":
        yield from required(config.form_id, "form_missing", "form_id")
        yield from required(config.assignee, "assignees_missing", "assignee")
    elif node.type == "action":
        yield from required(config.run, "action_missing", "run")
        if isinstance(config.run, TABLE_ACTIONS):
            yield from required(config.run.table_id, "table_missing", "run.table_id")
            if config.run.action != "table.find_row":
                yield from required(list(config.run.values), "values_missing", "run.values")
            if config.run.action != "table.insert_row":
                yield from required(config.run.match.column, "match_missing", "run.match.column")
        elif config.run is not None:
            yield from required(config.run.status, "status_missing", "run.status")
    elif node.type == "notify":
        yield from required(config.recipients, "recipients_missing", "recipients")
        yield from required(config.template, "template_missing", "template")
        yield from required(config.channels, "channels_missing", "channels")
    elif node.type == "wait":
        if config.duration is None and config.until is None and config.event is None:
            yield _issue("wait_missing", node, "config")
    elif node.type == "sub_workflow":
        yield from required(config.workflow_id, "workflow_missing", "workflow_id")

    escalation = _escalation(node)
    if escalation is not None:
        if escalation.kind == "notify":
            yield from required(escalation.recipients, "recipients_missing", "deadline.escalation.recipients")
            yield from required(config.channels, "channels_missing", "channels")
        elif node.type == "approval" and config.mode in ("all", "majority"):
            # one person can't cast the votes of several
            yield _issue("reassign_votes", node, "config.deadline.escalation")

    for field, rule in _people(node):
        if rule.kind == "role" and rule.role_id is None:
            yield _issue("role_missing", node, f"{field}.role_id")
        if rule.kind == "employee" and rule.employee_id is None:
            yield _issue("employee_missing", node, f"{field}.employee_id")
    yield from _unfinished_rules(node)


def _unfinished_rules(node: Any) -> Iterator[Issue]:
    """Rules the editor saved before everything in them was chosen. They are
    valid and give null, so the workflow would run and take the wrong way."""
    # _references asks for these by itself
    asked_for = set()
    if node.type == "notify" and node.config.template in WORKFLOW_TEMPLATES:
        asked_for = {f"config.params.{name}" for name in _placeholders(node.config.template)}
    for field, rule in _rules_of(node):
        _, part, *name = field.split(".")
        if part == "run":  # config.run.values.<column> or config.run.match.value
            name = [name[1]] if name[0] == "values" else [node.config.run.match.column or ""]
        if rule is None and part in ("fields", "params", "inputs", "run") and field not in asked_for and name[0]:
            yield _issue("value_missing", node, field, name=name[0])
        if context.has_date_not_chosen(rule):
            yield _issue("dates_missing", node, field)
        for kind in sorted(context.ids_not_chosen(rule)):
            yield _issue(f"rule_{kind}_missing", node, field)


# --- what it refers to ------------------------------------------------------------------


def _placeholders(template: str) -> list[str]:
    """What a template needs filled in, in any language."""
    names: dict[str, None] = {}
    for text in templates.TEMPLATES[template].values():
        for part in (text.title, text.body):
            names.update({name: None for _, name, _, _ in string.Formatter().parse(part) if name})
    return list(names)


def _used(document: WorkflowDocument) -> Iterator[tuple[str, Any, str, int]]:
    """Every row it refers to by id, also a unit or a role that a rule compares
    with: the kind, the node, where it is in the node, and the id."""
    for node in document.nodes:
        config = node.config
        if node.type in ("trigger", "form") and config.form_id is not None:
            yield "form", node, "config.form_id", config.form_id
        if node.type == "sub_workflow" and config.workflow_id is not None:
            yield "workflow", node, "config.workflow_id", config.workflow_id
        if node.type == "action" and isinstance(config.run, TABLE_ACTIONS) and config.run.table_id is not None:
            yield "table", node, "config.run.table_id", config.run.table_id
        for field, rule in _people(node):
            for kind in ("role", "unit", "employee"):
                value = getattr(rule, f"{kind}_id", None)
                if value is not None:
                    yield kind, node, f"{field}.{kind}_id", value
        for field, rule in _rules_of(node):
            for kind, value in dict.fromkeys(context.compared_ids(rule)):
                yield kind, node, field, value


def ids_used(document: WorkflowDocument) -> dict[str, set[int]]:
    """The ids of what a document refers to, by kind ("form", "role", "unit",
    "employee", "workflow", "table"). As written: nobody has checked that the
    organisation has them."""
    found: dict[str, set[int]] = defaultdict(set)
    for kind, _, _, value in _used(document):
        found[kind].add(value)
    return found


def _references(
    db: Session, document: WorkflowDocument, forms: dict[int, Any], live: dict[int, WorkflowDocument],
    tables: "Tables", *, organisation_id: int, workflow_id: Optional[int],
) -> Iterator[Issue]:
    """A row of another organisation reads as one that doesn't exist. One
    query per kind, however many nodes there are."""
    used: dict[str, list[tuple[Any, str, int]]] = defaultdict(list)
    for kind, node, field, value in _used(document):
        if kind == "workflow" and value == workflow_id:
            yield _issue("workflow_itself", node, field)
        else:
            used[kind].append((node, field, value))
    for node in document.nodes:
        config = node.config
        if node.type == "notify" and config.template:
            if config.template not in WORKFLOW_TEMPLATES:
                yield _issue("template_not_found", node, "config.template", template=config.template)
            else:
                for name in _placeholders(config.template):
                    if config.params.get(name) is None:
                        yield _issue("placeholder_missing", node, f"config.params.{name}", name=name)

    def ids(kind: str) -> list[int]:
        return sorted({value for _, _, value in used[kind]})

    existing = {
        "form": lambda: forms.keys(),
        "workflow": lambda: live.keys(),
        "table": lambda: tables.readable.keys(),
        "role": lambda: roles_repository.ids_in_organisation(db, ids("role"), organisation_id),
        "unit": lambda: units_repository.unit_ids_in_organisation(db, ids("unit"), organisation_id),
        "employee": lambda: employees_repository.active_ids_in_organisation(db, ids("employee"), organisation_id),
    }
    for kind, find in existing.items():
        if not used[kind]:
            continue
        found = find()
        for node, field, value in used[kind]:
            if value not in found:
                yield _issue(f"{kind}_not_found", node, field, id=value)
            elif kind == "form" and node.type == "form" and not forms[value].is_active:
                # nobody could answer it. A trigger's form may be switched on later
                yield _issue("form_inactive", node, field, id=value)
            elif kind == "form" and node.type == "form":
                # whoever the workflow asks is an employee, and the task says who
                if "employee" not in (forms[value].submitter_type or []):
                    yield _issue("form_step_not_employees", node, field)
                if behaviour.is_anonymous(forms[value]):
                    yield _issue("form_step_anonymous", node, field)


def _requester(document: WorkflowDocument, form: Any) -> Iterator[Issue]:
    """Steps that need the employee who sent the response, on a form that
    never has one: it is anonymous, or employees can't answer it. (On a form
    that takes customers too, only their responses have none.)"""
    if form is None:
        return
    if form.type != "questionnaire":
        # its answers can't be changed once sent, with or without a workflow
        for node in document.nodes:
            if node.type == "approval" and node.config.on_reject == "return":
                yield _issue("return_exam", node, "config.on_reject")
    if "employee" in (form.submitter_type or []) and not behaviour.is_anonymous(form):
        return
    for node in document.nodes:
        for field, rule in _people(node):
            theirs = rule.kind == "manager" or (rule.kind in ("unit_head", "role") and rule.unit_id is None)
            if rule.kind == "requester" or (theirs and rule.of == "requester"):
                yield _issue("requester_unknown", node, field)
        if node.type == "approval" and node.config.on_reject == "return":
            yield _issue("return_to_nobody", node, "config.on_reject")
        escalation = _escalation(node)
        if (
            node.type == "approval" and escalation is not None and escalation.kind == "reassign"
            and behaviour.is_anonymous(form)
        ):
            # deadlines._head: the head might be who sent it
            yield _issue("reassign_anonymous", node, "config.deadline.escalation")


# --- waiting, and other workflows -------------------------------------------------------


def _never_graded(document: WorkflowDocument, form: Any) -> list[Any]:
    """Its waits for a grade, when the responses of this form get none."""
    if form is None or is_scored(form.type, (form.snapshot or {}).get("scoring")):
        return []
    return [n for n in document.nodes if n.type == "wait" and n.config.event == "submission.graded"]


def _waits(document: WorkflowDocument, trigger: Any, form: Any) -> Iterator[Issue]:
    """A wait for what can't happen while it waits."""
    # its review can't be changed by hand then (submissions.service.change_review)
    held = any(n.type == "approval" for n in document.nodes) or (trigger is not None and not trigger.config.events)
    for node in _never_graded(document, form):
        yield _issue("wait_never_graded", node, "config.event")
    for node in document.nodes:
        if held and node.type == "wait" and node.config.event == "submission.reviewed":
            yield _issue("wait_review_held", node, "config.event")


def _started(document: WorkflowDocument) -> Counter[int]:
    """The workflows it starts, each with how many of its steps do."""
    return Counter(
        n.config.workflow_id for n in document.nodes
        if n.type == "sub_workflow" and n.config.workflow_id is not None
    )


def _live_below(
    db: Session, document: WorkflowDocument, shared: Shared, *, organisation_id: int, workflow_id: Optional[int]
) -> dict[int, WorkflowDocument]:
    """What runs of the workflows it starts, of those they start and so on, by
    workflow id: one query for each level, down to the deepest allowed. No
    further once there are more than one response may start: it is refused for
    that, and reading them all is what would take long."""
    found: dict[int, WorkflowDocument] = {}
    wanted = set(_started(document))
    for _ in range(MAX_DEPTH):
        new = wanted - found.keys() - {workflow_id}
        if not new or len(found) + len(new) > MAX_STARTED:
            break
        if shared.live is not None:
            level = {i: shared.live[i] for i in new if i in shared.live}
        else:
            level = {
                i: WorkflowDocument.model_validate(d)
                for i, d in repository.live_documents(db, sorted(new), organisation_id).items()
            }
        found.update(level)
        wanted = {started for i, d in level.items() for started in shared.started(i, d)}
    return found


class _Below:
    """What the workflows that a document starts come to, each worked out once
    however many steps start it."""

    def __init__(
        self, live: dict[int, WorkflowDocument], form: Any, shared: Shared, *, form_id: Optional[int],
        workflow_id: Optional[int], denied: set[int],
    ):
        self.live, self.form, self.workflow_id, self.denied = live, form, workflow_id, denied
        self.form_id, self._needs = form_id, shared.needs
        self._starts = {i: shared.started(i, d) for i, d in live.items()}
        self._runs: dict[tuple[int, int], int] = {}
        self._problems: dict[int, list[tuple[str, dict[str, Any]]]] = {}

    def runs(self, started: int, levels: int = MAX_DEPTH) -> int:
        """How many runs it comes to, itself and all below it."""
        if levels == 0:
            return 0
        key = (started, levels)
        if key not in self._runs:
            self._runs[key] = 1 + sum(
                times * self.runs(i, levels - 1) for i, times in self._starts.get(started, {}).items()
            )
        return self._runs[key]

    def _needs_of(self, started: int) -> set[str]:
        """What it needs of the response, which is the same one, and that hasn't."""
        key = (self.form_id, started)
        if key not in self._needs:
            document, needs = self.live[started], set()
            if self.form is not None and any(
                issue.code == "workflow_checks.requester_unknown" for issue in _requester(document, self.form)
            ):
                needs.add("workflow_needs_requester")
            if _never_graded(document, self.form):
                needs.add("wait_never_graded")
            if started in self.denied:
                # which table, or which of them uses it, isn't theirs to know
                needs.add("workflow_tables_denied")
            self._needs[key] = needs
        return self._needs[key]

    def problems(self, started: int) -> list[tuple[str, dict[str, Any]]]:
        """Why a step may not start this one, for what is below it."""
        if started not in self._problems:
            self._problems[started] = self._find(started)
        return self._problems[started]

    def _find(self, started: int) -> list[tuple[str, dict[str, Any]]]:
        below, level, depth = set(), {started}, 1
        while level and depth <= MAX_DEPTH and self.workflow_id not in level:
            below |= level
            level = {i for one in level for i in self._starts.get(one, ())}
            depth += 1
        if self.workflow_id in level:
            return [("workflow_cycle", {})]
        if level:
            return [("workflow_too_deep", {"limit": MAX_DEPTH})]
        needs = {name for i in below if i in self.live for name in self._needs_of(i)}
        return [
            (name, {}) for name in ("workflow_needs_requester", "wait_never_graded", "workflow_tables_denied")
            if name in needs
        ]


def _sub_workflows(
    document: WorkflowDocument, live: dict[int, WorkflowDocument], trigger: Any, form: Any, *,
    workflow_id: Optional[int], denied: set[int], shared: Shared,
) -> Iterator[Issue]:
    """`denied`: those among `live` that use a table the publisher can't (_out_of_reach)."""
    if trigger is not None and not trigger.config.events:
        for node in document.nodes:
            if node.type == "approval" and node.config.on_reject == "return":
                # the workflow that starts this one worked with the old answers
                yield _issue("return_in_sub", node, "config.on_reject")
        # neither is looked at when another workflow starts it, which gives it its fields
        if trigger.config.filter is not None:
            yield _issue("filter_in_sub", trigger, "config.filter")
        if trigger.config.fields:
            yield _issue("fields_in_sub", trigger, "config.fields")

    form_id = trigger.config.form_id if trigger is not None else None
    what_is_below = _Below(live, form, shared, form_id=form_id, workflow_id=workflow_id, denied=denied)
    looped = False
    for node in document.nodes:
        child = live.get(node.config.workflow_id) if node.type == "sub_workflow" else None
        if child is None:
            continue
        starts = next(n for n in child.nodes if n.type == "trigger").config
        if starts.events:
            yield _issue("workflow_has_events", node, "config.workflow_id")
        elif starts.form_id not in (None, form_id):
            yield _issue("workflow_other_form", node, "config.workflow_id")

        for name, params in what_is_below.problems(node.config.workflow_id):
            looped = looped or name in ("workflow_cycle", "workflow_too_deep")
            yield _issue(name, node, "config.workflow_id", **params)

    # of a loop, which is said already, there is no number
    runs = {
        n.id: what_is_below.runs(n.config.workflow_id) for n in document.nodes
        if n.type == "sub_workflow" and n.config.workflow_id not in (None, workflow_id)
    }
    if not looped and sum(runs.values()) > MAX_STARTED:
        most = max(runs, key=runs.__getitem__)
        yield _issue(
            "workflow_too_many", next(n for n in document.nodes if n.id == most), "config.workflow_id",
            limit=MAX_STARTED,
        )


# --- what its rules read ------------------------------------------------------------------


def _rules_of(node: Any) -> Iterator[tuple[str, Any]]:
    config = node.config
    if node.type == "trigger":
        yield "config.filter", config.filter
        yield from ((f"config.fields.{name}", rule) for name, rule in config.fields.items())
    elif node.type == "condition":
        yield from ((f"config.branches.{i}.when", b.when) for i, b in enumerate(config.branches))
    elif node.type == "notify":
        yield from ((f"config.params.{name}", rule) for name, rule in config.params.items())
    elif node.type == "wait":
        yield "config.until", config.until
    elif node.type == "sub_workflow":
        yield from ((f"config.inputs.{name}", rule) for name, rule in config.inputs.items())
    elif node.type == "action" and isinstance(config.run, TABLE_ACTIONS):
        if config.run.action != "table.insert_row":
            yield "config.run.match.value", config.run.match.value
        if config.run.action != "table.find_row":
            yield from ((f"config.run.values.{key}", rule) for key, rule in config.run.values.items())


def _rows(question: dict) -> int:
    """How many rows (a grid) or places (a ranking) an answer has."""
    if question.get("type") == "ranking":
        return len(question.get("options") or [])
    if question.get("type") in GRID_TYPES:
        return len((question.get("config") or {}).get("rows") or [])
    return 0


def _questions(form: Any) -> dict[str, dict]:
    fields = (form.snapshot or {}).get("fields") or []
    return {f.get("key"): f for f in fields if f.get("type") not in DISPLAY_TYPES}


def _rules(
    document: WorkflowDocument, trigger: Any, form: Any, forms: dict[int, Any], tables: "Tables"
) -> Iterator[Issue]:
    """`form` is the trigger's; without it (not found) its questions and
    hidden fields can't be checked. The same goes for a form step's, in `forms`."""
    questions, hidden = {}, set()
    if form is not None:
        questions = _questions(form)
        hidden = {h.key for h in behaviour.settings_of(form).hidden_fields}
    by_another_only = trigger is not None and not trigger.config.events
    no_form = by_another_only and trigger.config.form_id is None
    mapped = set(trigger.config.fields) if trigger is not None else set()
    deciding = {n.id for n in document.nodes if n.type in ("approval", "task", "form", "sub_workflow")}
    table_steps = _table_nodes(document)
    form_steps = {n.id: forms.get(n.config.form_id) for n in document.nodes if n.type == "form"}
    forward: dict[str, list[str]] = defaultdict(list)
    for edge in _followed(document):
        forward[edge.source].append(edge.target)
    after: dict[str, set[str]] = {}  # a node that rules read -> what comes after it

    def comes_after(node: Any, earlier: str) -> bool:
        if earlier not in after:
            after[earlier] = _reach(forward[earlier], forward)
        return node.id in after[earlier]

    def asks(key: str, row: Optional[int], questions: dict[str, dict], path: str) -> Optional[tuple[str, dict[str, Any]]]:
        question = questions.get(key)
        if question is None:
            return "rule_unknown_question", {"key": key}
        return ("rule_unknown_row", {"ref": path}) if row is not None and row >= _rows(question) else None

    def problem(path: Optional[str], node: Any) -> Optional[tuple[str, dict[str, Any]]]:
        if path is None:
            return "rule_computed_path", {}
        ref = context.parse_ref(path)
        if ref is None:
            return "rule_unknown_reference", {"ref": path}
        if ref.root in ("q", "hidden") and no_form:
            return "rule_needs_form", {"ref": path}
        if ref.root == "q" and form is not None:
            return asks(ref.name, ref.row, questions, path)
        if ref.root == "hidden" and form is not None and ref.name not in hidden:
            return "rule_unknown_hidden", {"name": ref.name}
        if node.type == "trigger" and ref.root in ("fields", "decisions", "forms", "rows"):
            return "rule_too_early", {"ref": path}
        # the workflow that starts it gives it fields nobody can list here
        if ref.root == "fields" and ref.name not in mapped and not by_another_only:
            return "rule_unmapped_field", {"name": ref.name}
        if ref.root in ("decisions", "forms"):
            if ref.root == "forms" and ref.name not in form_steps:
                return "rule_unknown_form_step", {"node": ref.name}
            if ref.name not in deciding:
                return "rule_unknown_decision", {"node": ref.name}
            # it needn't be on every way here: a step skipped reads as null
            if not comes_after(node, ref.name):
                return "rule_later_decision", {"node": ref.name}
            if ref.root == "forms" and form_steps[ref.name] is not None:
                return asks(ref.key, ref.row, _questions(form_steps[ref.name]), path)
        if ref.root == "rows":
            if ref.name not in table_steps:
                return "rule_unknown_table_step", {"node": ref.name}
            if not comes_after(node, ref.name):
                return "rule_later_row", {"node": ref.name}
            return tables.problem(table_steps[ref.name], ref)
        return None

    for node in document.nodes:
        for field, rule in _rules_of(node):
            for path in context.paths(rule):
                found = problem(path, node)
                if found is not None:
                    yield _issue(found[0], node, field, **found[1])


# --- data tables (E4.3) ---------------------------------------------------------------------


def _table_nodes(document: WorkflowDocument) -> dict[str, Any]:
    """The settings of its table steps, by node."""
    return {
        n.id: n.config.run for n in document.nodes if n.type == "action" and isinstance(n.config.run, TABLE_ACTIONS)
    }


@dataclass(frozen=True)
class Tables:
    """Those a document names and those their links lead to, as far as whoever
    publishes it may reach them: another reads as one that isn't there."""
    readable: dict[int, DataTable]
    writable: frozenset[int]

    def definition(self, table_id: Optional[int]) -> Optional[dict[str, Any]]:
        table = self.readable.get(table_id)
        return table.definition if table is not None else None

    def problem(self, run: Any, ref: context.Ref) -> Optional[tuple[str, dict[str, Any]]]:
        """Why a rows.* path of this step's row can't be read."""
        definition = self.definition(run.table_id)
        if definition is None:
            return None  # said at the step itself
        column = table_use.column_of(definition, ref.key)
        if column is None:
            return "rule_unknown_column", {"column": ref.key}
        if ref.linked is None:
            return None
        if column.get("table_id") is None:  # no link, or the row's own id
            return "rule_unknown_column", {"column": f"{ref.key}.{ref.linked}"}
        linked = self.definition(column["table_id"])
        if linked is None:
            return "linked_table_not_found", {"column": ref.key}
        if table_use.column_of(linked, ref.linked) is None:
            return "rule_unknown_column", {"column": f"{ref.key}.{ref.linked}"}
        return None


def _tables_of(
    db: Session, document: WorkflowDocument, organisation_id: int, publisher: Optional[EmployeePrincipal]
) -> Tables:
    ids = {run.table_id for run in _table_nodes(document).values()} - {None}
    found = data_tables_repository.get_tables(db, sorted(ids), organisation_id) if ids else {}
    linked = {c["table_id"] for t in found.values() for c in t.definition["columns"] if c["type"] == "link"}
    if linked - found.keys():
        found = {**found, **data_tables_repository.get_tables(db, sorted(linked - found.keys()), organisation_id)}

    def allowed(write: bool) -> dict[int, DataTable]:
        return {
            i: t for i, t in found.items()
            if publisher is None or data_tables_service.may_reach(t, publisher, write=write)
        }

    return Tables(allowed(False), frozenset(allowed(True)))


# of a table that whoever publishes it can't use as it does
_DENIED = frozenset(
    f"workflow_checks.{name}" for name in ("table_not_found", "table_write_denied", "linked_table_not_found")
)


def _out_of_reach(
    db: Session, live: dict[int, WorkflowDocument], organisation_id: int, publisher: Optional[EmployeePrincipal]
) -> set[int]:
    """The workflows it would start, or those would, that use a data table in a
    way the publisher can't: started from here, they would do it for them."""
    found = set()
    for workflow_id, document in live.items() if publisher is not None else ():
        steps = _table_nodes(document)
        if not steps:
            continue
        tables = _tables_of(db, document, organisation_id, publisher)
        trigger = next((n for n in document.nodes if n.type == "trigger"), None)
        issues = (*_rules(document, trigger, None, {}, tables), *_table_steps(document, trigger, None, {}, tables))
        if any(run.table_id not in tables.readable for run in steps.values()) or any(
            issue.code in _DENIED for issue in issues
        ):
            found.add(workflow_id)
    return found


def _table_steps(
    document: WorkflowDocument, trigger: Any, form: Any, forms: dict[int, Any], tables: Tables
) -> Iterator[Issue]:
    """What a table step does that its table, or whoever publishes it, doesn't
    allow. One whose table isn't found has said so (_references)."""
    steps = _table_nodes(document)
    known = table_use.Known(
        questions=_questions(form) if form is not None else {},
        form_steps={
            n.id: _questions(forms[n.config.form_id]) for n in document.nodes
            if n.type == "form" and n.config.form_id in forms
        },
        # a workflow that only another one starts gets its fields from there
        fields=trigger.config.fields if trigger is not None and trigger.config.events else {},
        rows={node_id: d for node_id, run in steps.items() if (d := tables.definition(run.table_id)) is not None},
        linked={i: t.definition for i, t in tables.readable.items()},
    )
    for node in document.nodes:
        run, definition = steps.get(node.id), known.rows.get(node.id)
        if run is None or definition is None:
            continue
        if run.action in table_use.WRITES and run.table_id not in tables.writable:
            yield _issue("table_write_denied", node, "config.run.table_id")
        named = [(key, f"config.run.values.{key}", f"config.run.values.{key}", rule)
                 for key, rule in getattr(run, "values", {}).items()]
        match = getattr(run, "match", None)
        if match is not None and match.column is not None:
            named.append((match.column, "config.run.match.column", "config.run.match.value", match.value))
        for key, at_column, at_value, rule in named:
            column = table_use.column_of(definition, key)
            # the id of a row that is added is nobody's to choose, and none is ever written
            if column is None or (key == "id" and (at_column != "config.run.match.column" or run.action in table_use.ADDS)):
                yield _issue("column_not_found", node, at_column, column=key)
                continue
            # an upsert writes what it looked for into the row it adds
            written = at_value != "config.run.match.value" or run.action in table_use.ADDS
            if written and column["type"] == "link":
                if tables.definition(column["table_id"]) is None:
                    yield _issue("linked_table_not_found", node, at_column, column=key)
            if not table_use.fits(rule, column, known):
                yield _issue(f"column_not_{column['type']}", node, at_value, column=key)
        if run.action in table_use.ADDS:
            filled = {key for key, *_ in named}
            for column in definition["columns"]:
                if column["required"] and column["key"] not in filled:
                    yield _issue("column_required", node, f"config.run.values.{column['key']}", column=column["key"])
