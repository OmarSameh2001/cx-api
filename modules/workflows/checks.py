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

from modules.employees import repository as employees_repository
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.dto import DISPLAY_TYPES, GRID_TYPES, is_scored
from modules.notifications import templates
from modules.roles import repository as roles_repository
from modules.units import repository as units_repository

from . import context, repository
from .document import MAX_DEPTH, Edge, WorkflowDocument, output_ports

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


def check(
    db: Session, document: WorkflowDocument, *, organisation_id: int, workflow_id: Optional[int]
) -> list[Issue]:
    """Every problem found; none means it may be published. `workflow_id` is
    the workflow's own id (None before it is saved)."""
    triggers = [n for n in document.nodes if n.type == "trigger"]
    form_ids = {n.config.form_id for n in document.nodes if n.type in ("trigger", "form")} - {None}
    # by id, only this organisation's published ones: all that is asked of a form in one query
    forms = forms_repository.published_snapshots(db, sorted(form_ids), organisation_id) if form_ids else {}
    trigger = triggers[0] if triggers else None
    # None: it has none, or one that isn't there, which is reported by itself
    form = forms.get(trigger.config.form_id) if trigger is not None else None
    live = _live_below(db, document, organisation_id=organisation_id, workflow_id=workflow_id)
    return [
        *_graph(document, triggers),
        *(issue for node in document.nodes for issue in _settings(node)),
        *_references(db, document, forms, live, organisation_id=organisation_id, workflow_id=workflow_id),
        *_requester(document, form),
        *_waits(document, trigger, form),
        *_sub_workflows(document, live, trigger, form, workflow_id=workflow_id),
        *_rules(document, trigger, form, forms),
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
        if config.run is not None:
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
        if rule is None and part in ("fields", "params", "inputs") and field not in asked_for:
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
    "employee", "workflow"). As written: nobody has checked that the
    organisation has them."""
    found: dict[str, set[int]] = defaultdict(set)
    for kind, _, _, value in _used(document):
        found[kind].add(value)
    return found


def _references(
    db: Session, document: WorkflowDocument, forms: dict[int, Any], live: dict[int, WorkflowDocument], *,
    organisation_id: int, workflow_id: Optional[int],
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


def _started(document: WorkflowDocument) -> set[int]:
    return {n.config.workflow_id for n in document.nodes if n.type == "sub_workflow"} - {None}


def _live_below(
    db: Session, document: WorkflowDocument, *, organisation_id: int, workflow_id: Optional[int]
) -> dict[int, WorkflowDocument]:
    """What runs of the workflows it starts, of those they start and so on, by
    workflow id: one query for each level, down to the deepest allowed."""
    found: dict[int, WorkflowDocument] = {}
    wanted = _started(document)
    for _ in range(MAX_DEPTH):
        new = wanted - found.keys() - {workflow_id}
        if not new:
            break
        level = {
            i: WorkflowDocument.model_validate(d)
            for i, d in repository.live_documents(db, sorted(new), organisation_id).items()
        }
        found.update(level)
        wanted = {i for d in level.values() for i in _started(d)}
    return found


def _sub_workflows(
    document: WorkflowDocument, live: dict[int, WorkflowDocument], trigger: Any, form: Any, *,
    workflow_id: Optional[int],
) -> Iterator[Issue]:
    if trigger is not None and not trigger.config.events:
        for node in document.nodes:
            if node.type == "approval" and node.config.on_reject == "return":
                # the workflow that starts this one worked with the old answers
                yield _issue("return_in_sub", node, "config.on_reject")

    form_id = trigger.config.form_id if trigger is not None else None
    for node in document.nodes:
        child = live.get(node.config.workflow_id) if node.type == "sub_workflow" else None
        if child is None:
            continue
        starts = next(n for n in child.nodes if n.type == "trigger").config
        if starts.events:
            yield _issue("workflow_has_events", node, "config.workflow_id")
        elif starts.form_id not in (None, form_id):
            yield _issue("workflow_other_form", node, "config.workflow_id")

        below, level, depth = set(), {node.config.workflow_id}, 1
        while level and depth <= MAX_DEPTH and workflow_id not in level:
            below |= level
            level = {i for started in level if started in live for i in _started(live[started])}
            depth += 1
        if workflow_id in level:
            yield _issue("workflow_cycle", node, "config.workflow_id")
        elif level:
            yield _issue("workflow_too_deep", node, "config.workflow_id", limit=MAX_DEPTH)
        else:
            # what those below need of the response, which is the same one
            started = [live[i] for i in below if i in live]
            if form is not None and any(
                issue.code == "workflow_checks.requester_unknown" for d in started for issue in _requester(d, form)
            ):
                yield _issue("workflow_needs_requester", node, "config.workflow_id")
            if any(_never_graded(d, form) for d in started):
                yield _issue("wait_never_graded", node, "config.workflow_id")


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


def _rules(document: WorkflowDocument, trigger: Any, form: Any, forms: dict[int, Any]) -> Iterator[Issue]:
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
    form_steps = {n.id: forms.get(n.config.form_id) for n in document.nodes if n.type == "form"}
    forward: dict[str, list[str]] = defaultdict(list)
    for edge in _followed(document):
        forward[edge.source].append(edge.target)
    after: dict[str, set[str]] = {}  # a deciding node -> what comes after it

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
        if node.type == "trigger" and ref.root in ("fields", "decisions", "forms"):
            return "rule_too_early", {"ref": path}
        # the workflow that starts it gives it fields nobody can list here
        if ref.root == "fields" and ref.name not in mapped and not by_another_only:
            return "rule_unmapped_field", {"name": ref.name}
        if ref.root in ("decisions", "forms"):
            if ref.root == "forms" and ref.name not in form_steps:
                return "rule_unknown_form_step", {"node": ref.name}
            if ref.name not in deciding:
                return "rule_unknown_decision", {"node": ref.name}
            if ref.name not in after:
                after[ref.name] = _reach(forward[ref.name], forward)
            # it needn't be on every way here: a step skipped reads as null
            if node.id not in after[ref.name]:
                return "rule_later_decision", {"node": ref.name}
            if ref.root == "forms" and form_steps[ref.name] is not None:
                return asks(ref.key, ref.row, _questions(form_steps[ref.name]), path)
        return None

    for node in document.nodes:
        for field, rule in _rules_of(node):
            for path in context.paths(rule):
                found = problem(path, node)
                if found is not None:
                    yield _issue(found[0], node, field, **found[1])
