"""SuggestedMarks -> GradingSuggestionsResponse: one suggestion per question
asked, in the form's order, with points kept within the question's weight."""

from .dto import GradingSuggestion, GradingSuggestionsResponse
from .material import Material
from .schema import SuggestedMarks


def to_response(result: SuggestedMarks, material: Material) -> GradingSuggestionsResponse:
    asked = {q.id: q for q in material.questions}
    marks = {}
    for mark in result.marks:
        # a mark for a question not asked is dropped; the first one counts
        if mark.question_id in asked and mark.question_id not in marks:
            marks[mark.question_id] = mark
    missing = [q.id for q in material.questions if q.id not in marks]
    if missing:
        # goes back to the model to fix
        raise ValueError(f"Give one mark for every question; none for ids {missing}")
    suggestions = []
    for q in material.questions:
        mark = marks[q.id]
        points = None if mark.points is None else round(min(max(mark.points, 0.0), q.max_points), 2)
        suggestions.append(GradingSuggestion(
            field_id=q.id, points=points, max_points=q.max_points, reason=mark.reason.strip(),
        ))
    return GradingSuggestionsResponse(suggestions=suggestions)
