from datetime import datetime
from typing import Annotated, Any, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from common.dto import CleanModel
from modules.schemas.dto import Table

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class _Body(CleanModel):
    model_config = ConfigDict(extra="forbid")


class TableCreate(_Body):
    name: Name
    description: Optional[Description] = None
    definition: Table


class TableUpdate(_Body):
    """Only what is sent changes. The name and the definition can't be null."""
    name: Name = ""
    description: Optional[Description] = None
    definition: Table = None


class TableSummary(BaseModel):
    id: int
    name: str
    description: Optional[str]
    created_by: Optional[int]
    created_at: datetime
    updated_at: datetime
    # whether the caller may add, change and delete its rows
    can_write: bool


class TableRead(TableSummary):
    definition: dict[str, Any]
    # send it back as If-Match to change the table
    etag: str


class RowWrite(_Body):
    """Values by column key. In a change, only the columns sent change and
    null empties one."""
    data: dict[str, Any]


class VersionRead(BaseModel):
    """A definition the table had, and since when."""
    model_config = ConfigDict(from_attributes=True)

    number: int
    definition: dict[str, Any]
    # nobody for the one a table had before versions were kept
    changed_by: Optional[int]
    changed_by_name: Optional[str] = None
    created_at: datetime


class WorkflowUse(BaseModel):
    """A workflow that reads or writes a table, and the columns it names."""
    id: int
    name: str
    columns: list[str]
    # for the check of a change only: what each step that can add a row fills
    adds: list[set[str]] = Field(default=[], exclude=True)


class TableUsage(BaseModel):
    count: int
    # empty for a caller without workflows:read
    workflows: list[WorkflowUse]


class RowRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    # a link is the id of the row it names
    data: dict[str, Any]
    # with expand: the linked rows' first text, by this table's column key.
    # A key is missing where the caller may not read the table it links to
    labels: Optional[dict[str, Optional[str]]] = None
    created_by: Optional[int]
    updated_by: Optional[int]
    created_at: datetime
    updated_at: datetime
