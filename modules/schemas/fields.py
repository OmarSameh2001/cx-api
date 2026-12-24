"""What every stored document (workflow, query, chart, dashboard, table) is
built from: strict models, and a rule as a field.

A stored document names its schema and version, "workflow/1.0". A 1.x change
only adds optional fields, so an older document still reads.
"""

from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, WithJsonSchema

from common.dto import CleanModel
from common.services.rules import RuleError, validate

# in a generated JSON Schema, stands for the rule format; the registry
# (modules/schemas/service.py) swaps it for a $ref to rule.schema.json's own
RULE_MARKER = "x-cx-rule"


def _valid_rule(rule: Any) -> Any:
    try:
        validate(rule)
    except RuleError as exc:
        raise ValueError(str(exc)) from None
    return rule


# a rule in the shared format (common/services/rules)
Rule = Annotated[Any, AfterValidator(_valid_rule), WithJsonSchema({RULE_MARKER: True})]
# a name rules can read after a dot, so without dots of its own
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,39}$")]
# an id the builder gives a part of a document
PartId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,40}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
# a database id: past this it isn't an integer column's value but an error
RowId = Annotated[int, Field(ge=1, le=2_147_483_647, strict=True)]


class Part(BaseModel):
    """A part of a document. An unknown field is an error, not dropped."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)


class Document(Part, CleanModel):
    """A whole stored document. Subclasses add `schema_`, its name and version."""

    def to_json(self) -> dict[str, Any]:
        """As it's stored: every default filled in."""
        return self.model_dump(mode="json", by_alias=True)
