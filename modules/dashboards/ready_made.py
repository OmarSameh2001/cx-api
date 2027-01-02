"""The dashboard every form has without anyone making it (T3.8.12), and every
workflow (T4.7.7): built each time it is asked for, and never saved."""

from typing import Any, Optional

from common import i18n
from modules.schemas.dto import GRID_COLUMNS, Chart, Dashboard, Dimension, GlobalFilter, Measure, Query, Sort, Widget

from .sources import SourceField

MAX_WIDGETS = 30
# how many bars a chart with no fixed list of values shows, the largest first
MAX_BARS = 20
MAX_DAYS = 10_000
MAX_TITLE = 120
# width and height on the grid
KPI, HALF, FULL = (3, 2), (6, 4), (12, 4)


class _Page:
    """Widgets placed left to right, on a new row when one doesn't fit."""

    def __init__(self, source: dict[str, Any]):
        self.source = source
        self.widgets: list[Widget] = []
        self.x = self.y = self.height = 0

    def add(
        self, size: tuple[int, int], kind: str, title: str, *, agg: str = "count", of: Optional[str] = None,
        by: Optional[str] = None, bucket: Optional[str] = None, largest: bool = False, limit: int = 1000,
        split: Optional[str] = None, only: Any = None, source: Optional[dict[str, Any]] = None,
    ) -> None:
        if len(self.widgets) == MAX_WIDGETS:
            return
        w, h = size
        if self.x + w > GRID_COLUMNS:
            self.x, self.y, self.height = 0, self.y + self.height, 0
        query = Query(
            source=source or self.source,
            measures=[Measure(name="value", agg=agg, field=of)],
            dimensions=[*([Dimension(field=by, bucket=bucket)] if by else []), *([Dimension(field=split)] if split else [])],
            filters=only,
            sort=[Sort(by="value", direction="desc")] if largest else [],
            limit=MAX_BARS if largest else limit,
        )
        self.widgets.append(Widget(
            id=f"w{len(self.widgets) + 1}", chart=Chart(type=kind, title=title, query=query),
            x=self.x, y=self.y, w=w, h=h,
        ))
        self.x, self.height = self.x + w, max(self.height, h)


def _add_chosen(page: _Page, f: SourceField, text: str, kinds: list[str]) -> None:
    """A widget per chart chosen for the question; written answers have none."""
    for kind in kinds:
        if kind == "average" and f.measure:
            page.add(KPI, "kpi", text, agg="avg", of=f.name)
        elif kind == "nps" and f.question_type == "nps":
            page.add(HALF, "nps", text, by=f.name)
        elif (kind in ("bar", "table") or (kind == "pie" and not f.multiple)) and f.dimension:
            page.add(HALF, kind, text, by=f.name, largest=f.question_type == "lookup")


def build(
    form_id: int, fields: dict[str, SourceField], *, scored: bool, place: Optional[str], employees: bool, locale: str,
    decided: bool = False, chosen: Optional[dict[str, list[str]]] = None,
) -> Dashboard:
    """`place`: "branch" or "unit", what its responses are counted under, if
    anything; `employees`: whether they can be about one; `decided`: whether
    one of them has a decision, so the time to it means something; `chosen`: by
    question key, the charts somebody chose for it (results.charts)."""
    def title(name: str) -> str:
        return i18n.t(f"dashboards.ready_{name}", locale)

    page = _Page({"type": "form", "form_id": form_id})
    page.add(KPI, "kpi", title("responses"))
    if scored:
        page.add(KPI, "kpi", title("average_score"), agg="avg", of="score")
    if decided:
        page.add(KPI, "kpi", title("decision_hours"), agg="avg", of="decision_hours")
    page.add(FULL, "line", title("over_time"), by="submitted_at", bucket="day", limit=MAX_DAYS)
    if place:
        page.add(HALF, "bar", title(f"by_{place}"), by=place, largest=True)
    if employees:
        page.add(HALF, "bar", title("by_employee"), by="employee", largest=True)
    for f in fields.values():
        if f.key is None or f.type == "date":
            continue
        # the question's own text, on one line
        text = " ".join(f.label.split())[:MAX_TITLE].strip()
        if chosen is not None and f.key in chosen:
            _add_chosen(page, f, text, chosen[f.key])
            continue
        if f.type == "number":
            page.add(KPI, "kpi", text, agg="avg", of=f.name)
        if f.dimension:
            page.add(HALF, "bar", text, by=f.name, largest=f.question_type == "lookup")

    wanted: list[Any] = ["submitted_at", place, "employee" if employees else None]
    return Dashboard(widgets=page.widgets, filters=[GlobalFilter(id=name, dimension=name) for name in wanted if name])


def build_workflow(workflow_id: int, *, people: bool, locale: str) -> Dashboard:
    """`people`: whether the caller may be told who has the tasks."""
    def title(name: str) -> str:
        return i18n.t(f"dashboards.ready_{name}", locale)

    def is_(field: str, value: str) -> dict[str, Any]:
        return {"==": [{"var": field}, value]}

    runs = {"type": "workflow", "workflow_id": workflow_id}
    opened, missed, decided = (
        is_("task_status", "open"), is_("deadline", "missed"),
        {"and": [is_("task_kind", "approval"), is_("task_status", "done")]},
    )
    page = _Page({"type": "workflow_tasks", "workflow_id": workflow_id})
    page.add(KPI, "kpi", title("runs"), source=runs)
    page.add(KPI, "kpi", title("open_tasks"), only=opened)
    page.add(KPI, "kpi", title("missed"), only=missed)
    page.add(KPI, "kpi", title("approval_hours"), agg="avg", of="task_hours", only=decided)
    page.add(HALF, "bar", title("approval_hours_by_step"), agg="avg", of="task_hours", by="step", largest=True, only=decided)
    page.add(HALF, "stacked_bar", title("deadlines_by_step"), by="step", split="deadline")
    page.add(FULL, "line", title("approval_hours_over_time"), agg="avg", of="task_hours", by="decided_at", bucket="week", only=decided)
    page.add(HALF, "bar", title("open_by_step"), by="step", largest=True, only=opened)
    if people:
        page.add(HALF, "bar", title("open_by_person"), by="assignee", largest=True, only=opened)
    page.add(HALF, "pie", title("runs_by_status"), by="run_status", source=runs)
    return Dashboard(widgets=page.widgets, filters=[GlobalFilter(id=name, dimension=name) for name in ("unit", "branch")])
