"""The dashboard every form has without anyone making it (T3.8.12): built from
its questions each time it is asked for, and never saved."""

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

    def __init__(self, form_id: int):
        self.form_id = form_id
        self.widgets: list[Widget] = []
        self.x = self.y = self.height = 0

    def add(
        self, size: tuple[int, int], kind: str, title: str, *, agg: str = "count", of: Optional[str] = None,
        by: Optional[str] = None, bucket: Optional[str] = None, largest: bool = False, limit: int = 1000,
    ) -> None:
        if len(self.widgets) == MAX_WIDGETS:
            return
        w, h = size
        if self.x + w > GRID_COLUMNS:
            self.x, self.y, self.height = 0, self.y + self.height, 0
        query = Query(
            source={"type": "form", "form_id": self.form_id},
            measures=[Measure(name="value", agg=agg, field=of)],
            dimensions=[Dimension(field=by, bucket=bucket)] if by else [],
            sort=[Sort(by="value", direction="desc")] if largest else [],
            limit=MAX_BARS if largest else limit,
        )
        self.widgets.append(Widget(
            id=f"w{len(self.widgets) + 1}", chart=Chart(type=kind, title=title, query=query),
            x=self.x, y=self.y, w=w, h=h,
        ))
        self.x, self.height = self.x + w, max(self.height, h)


def build(
    form_id: int, fields: dict[str, SourceField], *, scored: bool, place: Optional[str], employees: bool, locale: str,
    decided: bool = False,
) -> Dashboard:
    """`place`: "branch" or "unit", what its responses are counted under, if
    anything; `employees`: whether they can be about one; `decided`: whether
    one of them has a decision, so the time to it means something."""
    def title(name: str) -> str:
        return i18n.t(f"dashboards.ready_{name}", locale)

    page = _Page(form_id)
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
        if f.type == "number":
            page.add(KPI, "kpi", text, agg="avg", of=f.name)
        if f.dimension:
            page.add(HALF, "bar", text, by=f.name, largest=f.question_type == "lookup")

    wanted: list[Any] = ["submitted_at", place, "employee" if employees else None]
    return Dashboard(widgets=page.widgets, filters=[GlobalFilter(id=name, dimension=name) for name in wanted if name])
