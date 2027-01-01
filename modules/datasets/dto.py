import datetime as dt
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints

from common.dto import CleanModel

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
RoleId = Annotated[int, Field(ge=1, le=2_147_483_647)]
RecordsPath = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
# one name of the database's own; quoted wherever it is used
_Part = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f=/\\]+$")]


class _Body(CleanModel):
    model_config = ConfigDict(extra="forbid")


class UrlConnection(_Body):
    url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    # where the list of records is: "data.items"; empty to find it
    records_path: RecordsPath = ""


class DatabaseConnection(_Body):
    host: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=253, pattern=r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$",
    )]
    port: int = Field(ge=1, le=65535)
    database: _Part
    username: _Part
    password: SecretStr = Field(min_length=1, max_length=500)
    # "table", or "schema.table"
    table: _Part
    # off only for a server whose certificate no public authority signed
    verify_tls: bool = True


class _Shared(_Body):
    name: Name
    role_ids: list[RoleId] = Field(default=[], max_length=100)


class UrlCreate(_Shared):
    connection: UrlConnection


class DatabaseCreate(_Shared):
    kind: Literal["postgres", "mysql"]
    connection: DatabaseConnection


class DatasetUpdate(_Body):
    """Only what is sent changes."""
    name: Name = ""
    role_ids: list[RoleId] = Field(default=[], max_length=100)


class DatasetColumn(BaseModel):
    key: str
    name: str
    type: str


class DriftedColumn(DatasetColumn):
    # the column went, or is of another type now
    problem: Literal["missing", "type"]


class DatasetRead(BaseModel):
    id: int
    name: str
    kind: str
    columns: list[DatasetColumn]
    # None: a database's rows aren't counted
    row_count: Optional[int]
    drift: list[DriftedColumn]
    refreshed_at: dt.datetime
    # who may chart it and where it comes from, for whoever may change it. Never
    # the password, nor more of a URL than its host
    role_ids: Optional[list[int]]
    config: Optional[dict[str, Any]]
    can_edit: bool
    can_delete: bool


class DatasetList(BaseModel):
    items: list[DatasetRead]
