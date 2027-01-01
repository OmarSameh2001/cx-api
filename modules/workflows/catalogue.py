"""The node catalogue (T3.3.3): every node type of the workflow document, with
its ports, its JSON Schema and a sample to show what a filled one looks like."""

from functools import lru_cache
from typing import Any, get_args

from pydantic import BaseModel, ConfigDict, Field

from modules.schemas.service import json_schema

from .document import Node, output_ports

# the ids are made up: a sample shows the shape, it isn't saved as it is
_SAMPLES: dict[str, dict[str, Any]] = {
    "trigger": {
        "name": "Leave request sent",
        "config": {
            "events": ["submission.submitted"],
            "form_id": 1,
            "filter": {">": [{"var": "q.days"}, 0]},
            "fields": {"days": {"var": "q.days"}},
        },
    },
    "condition": {
        "name": "How long",
        "config": {"branches": [{"id": "long", "label": "Over 3 days", "when": {">": [{"var": "fields.days"}, 3]}}]},
    },
    "approval": {
        "name": "Manager approval",
        "config": {
            "approvers": [{"kind": "manager", "levels": 1}],
            "mode": "any",
            "on_reject": "route",
            "comment_required_on_reject": True,
        },
    },
    "task": {
        "name": "Update the roster",
        "config": {
            "assignees": [{"kind": "role", "role_id": 1, "unit_id": 1}],
            "instructions": "Add the leave to the roster.",
        },
    },
    "form": {
        "name": "Handover notes",
        "config": {
            "form_id": 1, "assignee": {"kind": "requester"}, "instructions": "Say who covers for you.",
        },
    },
    "action": {
        "name": "Mark approved",
        "config": {"run": {"action": "submission.set_review_status", "status": "approved"}},
    },
    "notify": {
        "name": "Tell the requester",
        "config": {
            "recipients": [{"kind": "requester"}],
            "template": "system.message",
            "params": {"title": "Leave request", "body": "Your request was decided."},
            "channels": ["in_app", "email"],
        },
    },
    "wait": {
        "name": "Wait a day",
        "config": {"duration": {"amount": 1, "unit": "days"}},
    },
    "sub_workflow": {
        "name": "Onboarding",
        "config": {"workflow_id": 1, "inputs": {"employee": {"var": "requester.id"}}},
    },
    "end": {
        "name": "Done",
        "config": {"outcome": "completed"},
    },
}
# their ports follow their config: see output_ports
_DYNAMIC_PORTS = {"condition", "approval", "wait"}


class NodeTypeRead(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    type: str
    # the ports of a node as first dropped on the canvas
    ports: list[str]
    dynamic_ports: bool
    schema_: dict[str, Any] = Field(alias="schema")
    sample: dict[str, Any]


def _models() -> dict[str, type[BaseModel]]:
    """The node models of the document's union, by type."""
    union = get_args(Node)[0]
    return {get_args(m.model_fields["type"].annotation)[0]: m for m in get_args(union)}


@lru_cache(maxsize=1)
def node_types() -> list[NodeTypeRead]:
    """Built once per process; callers only read it."""
    return [
        NodeTypeRead(
            type=type_,
            ports=output_ports(model(id=type_, type=type_)),
            dynamic_ports=type_ in _DYNAMIC_PORTS,
            schema=json_schema(model, f"cx-app/workflow-node-{type_}-1.0.schema.json", f"{type_} node"),
            sample={"id": type_, "type": type_, "position": {"x": 0, "y": 0}, **_SAMPLES[type_]},
        )
        for type_, model in _models().items()
    ]
