"""AI grading assist (T2.10.25): suggested marks, with reasons, for written
answers and uploads. Nothing is saved: a grader accepts each suggestion into
their marks and saves them as before (PUT /submissions/{id}/grading), which
the audit log records.

Only the questions, the author's reference answers and the respondent's
answers and uploads are sent to the AI provider, never who answered."""

from typing import Optional

from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from common.errors import AppError
from config import GradingEnv
from modules.ai.llm import generate_structured
from modules.auth.dto import EmployeePrincipal
from modules.files import service as files
from modules.files.purposes import MB
from modules.forms.dto import read_text_scoring
from modules.submissions import service as submissions
from modules.submissions.answer_rules import file_items

from .dto import GradingSuggestionsRequest, GradingSuggestionsResponse
from .mapper import to_response
from .material import Material, Question, Upload
from .prompts import DOCUMENT_TYPES, IMAGE_TYPES, build_messages
from .schema import SuggestedMarks


FEATURE = "grading_suggestions"  # env: AI_GRADING_SUGGESTIONS_PROVIDERS...
# the questions marked from what was written or uploaded
WRITTEN_TYPES = {"text", "long_text", "file"}
TEXT_FILE_TYPES = {"text/plain", "text/csv", "text/markdown"}
LANGUAGES = {"ar": "Arabic", "en": "English"}


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {})


def _cut(text: str) -> str:
    most = GradingEnv.AI_GRADING_MAX_TEXT_CHARS
    return text if len(text) <= most else text[:most] + " [cut]"


def _uploads(db: Session, submission, form, field, value, budget: list[int]) -> list[Upload]:
    """The answer's files that belong to it, read while `budget` (files left
    to send) lasts. Others are listed by name as unreadable."""
    stored = files.stored_answer_files(
        db, organisation_id=form.organisation_id, form_id=submission.form_id, field_id=field.id,
        submission_id=submission.id, values=file_items(value),
    )
    uploads = []
    for file in stored:
        upload = Upload(name=file.name, content_type=file.content_type or "")
        readable = upload.content_type in IMAGE_TYPES | DOCUMENT_TYPES | TEXT_FILE_TYPES
        if readable and budget[0] > 0:
            data = files.read_bytes(file, max_bytes=int(GradingEnv.AI_GRADING_MAX_FILE_MB * MB))
            if data is not None:
                budget[0] -= 1
                if upload.content_type in TEXT_FILE_TYPES:
                    upload.text = _cut(data.decode("utf-8", errors="replace"))
                else:
                    upload.data = data
        uploads.append(upload)
    return uploads


def collect(
    db: Session, submission_id: int, payload: GradingSuggestionsRequest, employee: EmployeePrincipal, locale: str,
) -> Material:
    """The questions to mark, with their answers, after the same checks as
    grading by hand (submissions.service.gradable)."""
    submission, form = submissions.gradable(db, submission_id, employee)
    graded = {f.id: f for f in form.fields if submissions.grade_kind(f) is not None}
    if payload.field_ids is None:
        # those waiting for a grader, without points from one yet
        entered = ((submission.grading or {}).get("questions") or {})
        waiting = (submission.scores or {}).get("pending") or []
        wanted = [i for i in waiting if i in graded and (entered.get(str(i)) or {}).get("points") is None]
    else:
        wanted = list(dict.fromkeys(payload.field_ids))
        for field_id in wanted:
            if field_id not in graded:
                raise AppError(422, "submissions.grade_unknown_question", id=field_id)
            if graded[field_id].type not in WRITTEN_TYPES:
                raise AppError(422, "submissions.suggest_not_written", id=field_id)

    answers = submission.answers or {}
    path = submissions.path_of(form, answers, submission.hidden_fields, submissions.respondent_of(submission))
    section_ids = {s["id"] for s in form.sections or []}
    budget = [GradingEnv.AI_GRADING_MAX_FILES]
    questions = []
    for f in sorted((graded[i] for i in wanted), key=lambda f: f.order):
        on_path = f.id in path.shown and (not section_ids or f.section_id in (path.visited or set()))
        value = answers.get(str(f.id))
        if f.type not in WRITTEN_TYPES or not on_path or _blank(value):
            continue
        q = Question(
            id=f.id, type=f.type, question=f.question or "", max_points=f.score_weight,
            help_text=f.help_text or None, reference=(f.right_answer or "").strip() or None,
            accepted=read_text_scoring(getattr(f, "scoring", None)).accepted if f.type == "text" else [],
        )
        if f.type == "file":
            q.uploads = _uploads(db, submission, form, f, value, budget)
        else:
            q.answer = _cut(str(value))
        questions.append(q)
        if len(questions) >= GradingEnv.AI_GRADING_MAX_QUESTIONS:
            break
    material = Material(form_name=form.name or "", language=LANGUAGES.get(locale, "English"), questions=questions)
    # everything needed is plain data now: free the connection while the model thinks
    db.rollback()
    return material


async def suggest(
    db: Session, submission_id: int, payload: GradingSuggestionsRequest, employee: EmployeePrincipal,
    locale: Optional[str] = "en",
) -> GradingSuggestionsResponse:
    material = await run_in_threadpool(collect, db, submission_id, payload, employee, locale or "en")
    if not material.questions:
        return GradingSuggestionsResponse(suggestions=[])
    return await generate_structured(
        FEATURE, SuggestedMarks, build_messages(material), lambda result: to_response(result, material),
    )
