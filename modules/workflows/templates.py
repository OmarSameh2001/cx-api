"""Workflow templates (T3.9.1, T3.9.2): documents to start from, with what is
the organisation's own (a form, a role, a unit) left null.

A client creates one with the ordinary POST /workflows. Nothing here reads or
writes the database. `choose` lists what must be filled in before publishing,
because a null unit_id silently means "the requester's unit", which the
publish check doesn't report.
"""

from typing import Any, Literal

from pydantic import BaseModel

from common import i18n

from .document import WorkflowDocument

# a step's room on the canvas is 240 x 110 (cx-front utils/workflow/document-edit.ts)
_ROW = 200
_SIDE = 320


class Choose(BaseModel):
    node_id: str
    field: str  # a dotted path inside the node, as IssueRead.field has it
    kind: Literal["form", "role", "unit"]


class TemplateRead(BaseModel):
    key: str
    name: str
    description: str
    document: dict[str, Any]
    choose: list[Choose]


def _node(id: str, type: str, name: str, x: int, row: int, **config: Any) -> dict[str, Any]:
    return {"id": id, "type": type, "name": name, "position": {"x": x, "y": row * _ROW}, "config": config}


def _edges(*links: tuple[str, str, str]) -> list[dict[str, Any]]:
    return [{"id": f"e{i}", "source": s, "port": port, "target": t} for i, (s, port, t) in enumerate(links, 1)]


def _deadline(escalation: dict[str, Any]) -> dict[str, Any]:
    """24 working hours, a reminder at three quarters, then `escalation`."""
    return {"amount": 24, "unit": "hours", "clock": "business", "remind_at_percent": 75, "escalation": escalation}


def _reassign(head: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "reassign", "to": head}


def _approval(id: str, name: str, x: int, row: int, approver: dict[str, Any], escalation: dict[str, Any]) -> dict[str, Any]:
    return _node(
        id, "approval", name, x, row, approvers=[approver], mode="any", on_reject="route",
        comment_required_on_reject=True, channels=["in_app", "email"], deadline=_deadline(escalation),
    )


def _review(id: str, name: str, x: int, row: int, status: str) -> dict[str, Any]:
    return _node(id, "action", name, x, row, run={"action": "submission.set_review_status", "status": status})


def _leave_request(locale: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A chain of approvals only: no balance, no table is written."""
    def t(name: str) -> str:
        return i18n.t(f"workflow_templates.leave_request_{name}", locale)

    # grouped as the rule editor writes rules, so it can be edited there
    # Turned around so that it fails safe: only 1 to 3 counted days skip HR.
    # Swapped dates count 0 and a missing date counts null, and both would
    # have passed "more than 3" and skipped HR; now they take "default" to HR.
    working_days = {"var": "fields.working_days"}
    short_leave = {"and": [{"and": [{">=": [working_days, 1]}, {"<=": [working_days, 3]}]}]}
    nodes = [
        _node(
            "start", "trigger", t("start"), 0, 0, events=["submission.submitted"], form_id=None,
            fields={"working_days": {"working_days_between": [{"var": "q.start_date"}, {"var": "q.end_date"}]}},
        ),
        # the head of the requester's own unit: no unit on purpose
        _approval(
            "manager", t("manager"), 0, 1, {"kind": "manager", "of": "requester", "levels": 1},
            _reassign({"kind": "unit_head", "of": "requester", "unit_id": None}),
        ),
        _node("how_long", "condition", t("how_long"), 0, 2, branches=[{"id": "short", "label": t("short"), "when": short_leave}]),
        _approval(
            "hr", t("hr"), _SIDE, 3, {"kind": "role", "of": "requester", "role_id": None, "unit_id": None},
            _reassign({"kind": "unit_head", "of": "requester", "unit_id": None}),
        ),
        _review("mark_approved", t("mark_approved"), 0, 4, "approved"),
        _review("mark_rejected", t("mark_rejected"), _SIDE, 4, "rejected"),
        # an end with these outcomes tells the requester
        _node("approved", "end", t("approved"), 0, 5, outcome="approved"),
        _node("rejected", "end", t("rejected"), _SIDE, 5, outcome="rejected"),
    ]
    edges = _edges(
        ("start", "next", "manager"), ("manager", "approved", "how_long"), ("manager", "rejected", "mark_rejected"),
        ("how_long", "short", "mark_approved"), ("how_long", "default", "hr"),
        ("hr", "approved", "mark_approved"), ("hr", "rejected", "mark_rejected"),
        ("mark_approved", "next", "approved"), ("mark_rejected", "next", "rejected"),
    )
    return {"schema": "workflow/1.0", "nodes": nodes, "edges": edges}, [
        {"node_id": "start", "field": "config.form_id", "kind": "form"},
        {"node_id": "hr", "field": "config.approvers.0.role_id", "kind": "role"},
        {"node_id": "hr", "field": "config.approvers.0.unit_id", "kind": "unit"},
        {"node_id": "hr", "field": "config.deadline.escalation.to.unit_id", "kind": "unit"},
    ]


def _tell_the_manager_above() -> dict[str, Any]:
    """Tells the subject's manager's manager and leaves the task where it is.
    Not a reassign to the head of the subject's unit: that can be the rated
    employee, who would then read the response about themselves. The
    management chain above the subject never holds the subject. Without a
    second level the job tells those asked instead (deadlines._escalate)."""
    return {"kind": "notify", "recipients": [{"kind": "manager", "of": "subject", "levels": 2}]}


def _corrective_action(locale: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    def t(name: str) -> str:
        return i18n.t(f"workflow_templates.corrective_action_{name}", locale)

    # Written as the rule editor writes groups. A response with no score (or one
    # still waiting for a grader) is null, which is never below 60; with no
    # employee it is about, subject.id is null and the response is passed over.
    low_and_about_someone = {"and": [{"and": [
        {"<": [{"var": "submission.score"}, 60]},
        {"not": {"empty": {"var": "subject.id"}}},
    ]}]}
    nodes = [
        _node(
            "start", "trigger", t("start"), 0, 0, events=["submission.graded"], form_id=None,
            filter=low_and_about_someone,
        ),
        _node(
            "follow_up", "task", t("follow_up"), 0, 1,
            assignees=[{"kind": "manager", "of": "subject", "levels": 1}], instructions=t("follow_up_instructions"),
            channels=["in_app", "email"], deadline=_deadline(_tell_the_manager_above()),
        ),
        _node("done", "end", t("done"), 0, 2, outcome="completed"),
    ]
    edges = _edges(("start", "next", "follow_up"), ("follow_up", "next", "done"))
    return {"schema": "workflow/1.0", "nodes": nodes, "edges": edges}, [
        {"node_id": "start", "field": "config.form_id", "kind": "form"},
    ]


def _words(prefix: str, locale: str):
    return lambda name: i18n.t(f"workflow_templates.{prefix}_{name}", locale)


def _role_in_unit() -> dict[str, Any]:
    return {"kind": "role", "of": "requester", "role_id": None, "unit_id": None}


def _to_unit_head() -> dict[str, Any]:
    """The head of a unit that is chosen: a sender may be unknown."""
    return _reassign({"kind": "unit_head", "of": "requester", "unit_id": None})


def _task(id: str, name: str, x: int, row: int, assignee: dict[str, Any], instructions: str) -> dict[str, Any]:
    return _node(
        id, "task", name, x, row, assignees=[assignee], instructions=instructions,
        channels=["in_app", "email"], deadline=_deadline(_to_unit_head()),
    )


def _start(t) -> dict[str, Any]:
    return _node("start", "trigger", t("start"), 0, 0, events=["submission.submitted"], form_id=None)


_FORM = {"node_id": "start", "field": "config.form_id", "kind": "form"}


def _choose_role(node_id: str, rules: str) -> list[dict[str, Any]]:
    """The role and unit of a step's first rule, and the unit whose head the
    step moves to when it is late."""
    return [
        {"node_id": node_id, "field": f"config.{rules}.0.role_id", "kind": "role"},
        {"node_id": node_id, "field": f"config.{rules}.0.unit_id", "kind": "unit"},
        {"node_id": node_id, "field": "config.deadline.escalation.to.unit_id", "kind": "unit"},
    ]


def _complaint(locale: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    t = _words("complaint", locale)
    nodes = [
        _start(t),
        _task("triage", t("triage"), 0, 1, _role_in_unit(), t("triage_instructions")),
        _task("resolve", t("resolve"), 0, 2, _role_in_unit(), t("resolve_instructions")),
        _approval("check", t("check"), 0, 3, _role_in_unit(), _to_unit_head()),
        _task("rework", t("rework"), _SIDE, 4, _role_in_unit(), t("rework_instructions")),
        # nobody is told when the response is anonymous: it has no requester
        _node(
            "tell", "notify", t("tell"), 0, 5, recipients=[{"kind": "requester"}], template="system.message",
            params={"title": t("message_title"), "body": t("message_body")}, channels=["in_app", "email"],
        ),
        _node("done", "end", t("done"), 0, 6, outcome="completed"),
    ]
    edges = _edges(
        ("start", "next", "triage"), ("triage", "next", "resolve"), ("resolve", "next", "check"),
        ("check", "approved", "tell"), ("check", "rejected", "rework"), ("rework", "next", "tell"),
        ("tell", "next", "done"),
    )
    return {"schema": "workflow/1.0", "nodes": nodes, "edges": edges}, [
        _FORM, *_choose_role("triage", "assignees"), *_choose_role("resolve", "assignees"),
        *_choose_role("check", "approvers"), *_choose_role("rework", "assignees"),
    ]


def _approval_chain(t, steps: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    """Approvals one after another; a rejection by any of them ends it."""
    last = len(steps)
    nodes = [_start(t)]
    links = [("start", "next", steps[0][0])]
    for row, (id, approver, escalation) in enumerate(steps, 1):
        nodes.append(_approval(id, t(id), 0, row, approver, escalation))
        after = steps[row][0] if row < last else "mark_approved"
        links += [(id, "approved", after), (id, "rejected", "mark_rejected")]
    nodes += [
        _review("mark_approved", t("mark_approved"), 0, last + 1, "approved"),
        _review("mark_rejected", t("mark_rejected"), _SIDE, last + 1, "rejected"),
        _node("approved", "end", t("approved"), 0, last + 2, outcome="approved"),
        _node("rejected", "end", t("rejected"), _SIDE, last + 2, outcome="rejected"),
    ]
    links += [("mark_approved", "next", "approved"), ("mark_rejected", "next", "rejected")]
    return {"schema": "workflow/1.0", "nodes": nodes, "edges": _edges(*links)}


def _manager() -> dict[str, Any]:
    return {"kind": "manager", "of": "requester", "levels": 1}


def _above() -> dict[str, Any]:
    return _reassign({"kind": "unit_head", "of": "requester", "unit_id": None})


def _expense(locale: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Finance is always asked: which question holds the amount isn't known here."""
    document = _approval_chain(_words("expense", locale), [
        ("manager", _manager(), _above()), ("finance", _role_in_unit(), _to_unit_head()),
    ])
    return document, [_FORM, *_choose_role("finance", "approvers")]


def _hiring(locale: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    document = _approval_chain(_words("hiring", locale), [
        ("screening", _role_in_unit(), _to_unit_head()), ("manager", _manager(), _above()),
        ("final", _role_in_unit(), _to_unit_head()),
    ])
    return document, [_FORM, *_choose_role("screening", "approvers"), *_choose_role("final", "approvers")]


def _onboarding(locale: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One task after another: steps can't run side by side."""
    t = _words("onboarding", locale)
    nodes = [
        _start(t),
        _task("hr", t("hr"), 0, 1, _role_in_unit(), t("hr_instructions")),
        _task("it", t("it"), 0, 2, _role_in_unit(), t("it_instructions")),
        _node(
            "manager", "task", t("manager"), 0, 3, assignees=[_manager()], instructions=t("manager_instructions"),
            channels=["in_app", "email"], deadline=_deadline(_above()),
        ),
        _node("done", "end", t("done"), 0, 4, outcome="completed"),
    ]
    edges = _edges(("start", "next", "hr"), ("hr", "next", "it"), ("it", "next", "manager"), ("manager", "next", "done"))
    return {"schema": "workflow/1.0", "nodes": nodes, "edges": edges}, [
        _FORM, *_choose_role("hr", "assignees"), *_choose_role("it", "assignees"),
    ]


_TEMPLATES = {
    "leave_request": _leave_request, "corrective_action": _corrective_action, "complaint": _complaint,
    "expense": _expense, "hiring": _hiring, "onboarding": _onboarding,
}


def templates(locale: str) -> list[TemplateRead]:
    """Every template, in the caller's language. Each document is checked as
    it is made, so one that couldn't be saved never leaves here."""
    found = []
    for key, build in _TEMPLATES.items():
        raw, choose = build(locale)
        found.append(TemplateRead(
            key=key, name=i18n.t(f"workflow_templates.{key}_name", locale),
            description=i18n.t(f"workflow_templates.{key}_description", locale),
            document=WorkflowDocument.model_validate(raw).to_json(), choose=[Choose(**c) for c in choose],
        ))
    return found
