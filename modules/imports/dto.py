from typing import Literal, Optional

from pydantic import BaseModel

ImportKind = Literal["employees", "units", "customers"]

# a workbook bigger than this is refused before it's opened
MAX_FILE_BYTES = 2 * 1024 * 1024
# data rows, not counting the header
MAX_ROWS = 2000


class ImportRowError(BaseModel):
    # the row number as Excel shows it (the header is row 1); None: the file
    row: Optional[int] = None
    # the column's key, as in the template's header
    column: Optional[str] = None
    code: str
    message: str


class ImportResult(BaseModel):
    """A checked spreadsheet (T2.5.5, T2.5.6). Nothing is saved unless the
    file has no errors and commit was asked for: all rows or none."""
    # data_table: rows of one of the organisation's own tables (E4.3)
    kind: ImportKind | Literal["data_table"]
    rows: int = 0
    # rows that add a record, change one, or match one exactly
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    errors: list[ImportRowError] = []
    committed: bool = False
