"""The schema registry (T3.3.1): a JSON Schema for every stored document,
generated from its model, and reading a stored document by the name and version
it carries."""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from common.services import rules
from modules.workflows.document import WorkflowDocument

from .dto import CalculatedMeasure, Chart, Dashboard, FormVersionSnapshot, Query, SchemaRead, Table
from .fields import RULE_MARKER, Document

_RULE_SCHEMA = Path(rules.__file__).with_name("rule.schema.json")
_DOCUMENTS: dict[str, type[Document]] = {
    "workflow": WorkflowDocument,
    "query": Query,
    "measure": CalculatedMeasure,
    "chart": Chart,
    "dashboard": Dashboard,
    "table": Table,
}
_NAME_VERSION = re.compile(r"([a-z-]+)/([0-9]{1,4})\.([0-9]{1,4})")


def read(document: dict) -> Document:
    """A stored document, by the model its "schema" names. ValueError for a
    name or major version we don't have, a minor newer than ours (it may hold
    fields we would refuse), or a document that doesn't fit."""
    stated = document.get("schema") if isinstance(document, dict) else None
    match = _NAME_VERSION.fullmatch(stated) if isinstance(stated, str) else None
    model = _DOCUMENTS.get(match[1]) if match else None
    if model is None:
        raise ValueError(f"unknown document schema: {stated!r}")
    major, minor = _version_of(model).split(".")
    if int(match[2]) != int(major) or int(match[3]) > int(minor):
        raise ValueError(f"unsupported document version: {stated}")
    return model.model_validate(document)


def _version_of(model: type[Document]) -> str:
    return model.model_fields["schema_"].default.split("/")[1]


def json_schema(model: type[BaseModel], schema_id: str, title: str) -> dict[str, Any]:
    """The model as a self-contained JSON Schema 2020-12: each rule field
    refers to rule.schema.json's definitions, carried in "$defs"."""
    schema = model.model_json_schema(by_alias=True)
    used_rules = _finish(schema)
    if used_rules:
        rule_defs = json.loads(_RULE_SCHEMA.read_text(encoding="utf-8"))["$defs"]
        defs = schema.setdefault("$defs", {})
        clash = defs.keys() & rule_defs.keys()
        if clash:
            raise RuntimeError(f"a model is named like a rule definition: {sorted(clash)}")
        defs.update(rule_defs)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": schema_id,
        **schema,
        "title": title,
    }


def _finish(node: Any) -> bool:
    """Swaps the rule markers for a $ref, in place; whether there were any."""
    if isinstance(node, list):
        return any([_finish(item) for item in node])
    if not isinstance(node, dict):
        return False
    found = node.pop(RULE_MARKER, False)
    if found:
        node["$ref"] = "#/$defs/rule"
    # a dict with named keys: pydantic refuses other keys but doesn't say so
    if "patternProperties" in node:
        node.setdefault("additionalProperties", False)
    return any([_finish(value) for value in node.values()]) or found


def _entry(name: str, version: str, schema: dict, *, read_only: bool = False) -> SchemaRead:
    return SchemaRead(name=name, version=version, read_only=read_only, schema=schema)


@lru_cache(maxsize=1)
def schemas() -> tuple[SchemaRead, ...]:
    """Every schema, built once per process."""
    out = [
        _entry(name, _version_of(model), json_schema(
            model, f"cx-app/{name}-{_version_of(model)}.schema.json", name.capitalize()
        ))
        for name, model in _DOCUMENTS.items()
    ]
    out.append(_entry("rule", "1.0", json.loads(_RULE_SCHEMA.read_text(encoding="utf-8"))))
    out.append(_entry(
        "form-version", "1.0",
        json_schema(FormVersionSnapshot, "cx-app/form-version-1.0.schema.json", "Form version"),
        read_only=True,
    ))
    return tuple(out)
