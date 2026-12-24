from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from common.dto import BAD_TEXT_MESSAGE, is_clean_text

WorkflowStatus = Literal["draft", "live", "retired"]


def _clean(text: str) -> str:
    if not is_clean_text(text):
        raise ValueError(BAD_TEXT_MESSAGE)
    return text


# not CleanStr: pydantic doesn't check min_length on it once it's stripped
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120), AfterValidator(_clean)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000), AfterValidator(_clean)]


class WorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    description: Optional[Description] = None
    # a workflow document (document.py); the service checks it, so an error
    # can name the field. Without one it starts empty
    document: Optional[dict[str, Any]] = None


class WorkflowUpdate(BaseModel):
    """Only what is sent changes. The name and the document can't be null."""
    model_config = ConfigDict(extra="forbid")

    name: Name = ""
    description: Optional[Description] = None
    document: dict[str, Any] = {}


class WorkflowSummary(BaseModel):
    id: int
    name: str
    description: Optional[str]
    status: WorkflowStatus
    # the version that runs, or ran before it was retired
    version: Optional[int]
    created_by: Optional[int]
    created_at: datetime
    updated_at: datetime


class WorkflowRead(WorkflowSummary):
    document: dict[str, Any]
    # a fingerprint of the draft: send it back as If-Match to save or publish
    draft_etag: str
    has_unpublished_changes: bool


class VersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    number: int
    published_at: datetime
    published_by: Optional[int]


class VersionRead(VersionSummary):
    document: dict[str, Any]


class IssueRead(BaseModel):
    """Something to fix before publishing, and where."""
    code: str
    node_id: Optional[str]
    edge_id: Optional[str]
    field: Optional[str] = Field(description="a dotted path inside the node, e.g. config.approvers.0.role_id")
    message: str


class CheckRead(BaseModel):
    issues: list[IssueRead]
