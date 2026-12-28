from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from common.dto import CleanModel
from pydantic import ConfigDict, Field, StringConstraints, field_validator

from modules.organisations.dto import RespondentBrand
from modules.forms.dto import FormTheme, SectionTarget, respondent_config


SubmissionStatusT = Literal["in_progress", "submitted", "late", "expired"]


def _theme_or_none(v: Any) -> Optional[FormTheme]:
    """A stored theme that no longer fits is left out rather than break the form."""
    if v is None or isinstance(v, FormTheme):
        return v
    try:
        return FormTheme.model_validate(v)
    except ValueError:
        return None


class SubmissionStartRequest(CleanModel):
    form_id: int
    # a signed prefilled link's token (T2.2.7); used when a new attempt starts
    prefill: Optional[str] = Field(default=None, max_length=8192)
    # who and which branch the response is about, when the form asks (T2.5.1);
    # a prefilled link's subject wins
    subject_employee_id: Optional[int] = None
    subject_unit_id: Optional[int] = None


class SubjectPick(CleanModel):
    """A signed-in respondent's choice of subject (T2.5.1). Both are replaced:
    null clears one."""
    model_config = ConfigDict(extra="forbid")
    employee_id: Optional[int] = None
    unit_id: Optional[int] = None


class SubjectOption(CleanModel):
    id: int
    name: str
    # employees: their unit; units: their type
    detail: Optional[str] = None


class RespondentSubject(CleanModel):
    """What the form asks about the subject and what is set (T2.5.1)."""
    employee: Literal["off", "optional", "required"] = "off"
    unit: Literal["off", "optional", "required"] = "off"
    employee_id: Optional[int] = None
    unit_id: Optional[int] = None
    employee_name: Optional[str] = None
    unit_name: Optional[str] = None
    # set by a signed link: the respondent can't change it
    locked: bool = False


MAX_GRADE_COMMENT = 2000
MAX_OVERRIDE_REASON = 500


class QuestionGrade(CleanModel):
    """A grader's marks on one question (T2.4.6)."""
    model_config = ConfigDict(extra="forbid")
    # up to the question's weight; None: its own score stands (or, graded by
    # hand, it still awaits one)
    points: Optional[float] = Field(default=None, ge=0)
    # shown to the respondent with their results
    comment: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_GRADE_COMMENT)]] = None

    @field_validator("comment")
    @classmethod
    def _blank_is_none(cls, v):
        return v or None


class ScoreOverride(CleanModel):
    model_config = ConfigDict(extra="forbid")
    score: float = Field(ge=0, le=100)
    # why: for reviewers and the audit log, never the respondent
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_OVERRIDE_REASON)]


class GradingUpdate(CleanModel):
    """Everything graders entered on a submission; replaces what it had."""
    model_config = ConfigDict(extra="forbid")
    questions: dict[int, QuestionGrade] = Field(default_factory=dict, max_length=500)
    override: Optional[ScoreOverride] = None


MAX_BULK_GRADES = 100


class BulkGradeItem(CleanModel):
    """Marks for one submission in a bulk grade (T2.11.16): the questions
    named are marked, the others keep what they had."""
    model_config = ConfigDict(extra="forbid")
    submission_id: int
    questions: dict[int, QuestionGrade] = Field(min_length=1, max_length=500)


class BulkGrading(CleanModel):
    model_config = ConfigDict(extra="forbid")
    items: list[BulkGradeItem] = Field(min_length=1, max_length=MAX_BULK_GRADES)


class BulkGradeResult(CleanModel):
    submission_id: int
    ok: bool
    score: Optional[float] = None
    # why it wasn't graded: the error code and its text in the caller's language
    error: Optional[str] = None
    message: Optional[str] = None


class BulkGradingResponse(CleanModel):
    graded: int
    failed: int
    results: list[BulkGradeResult]


class SubmissionEdit(CleanModel):
    """A submitted response's new answers, all of them (T2.2.11)."""
    answers: dict[str, Any]


class EndingRead(CleanModel):
    """The ending screen a response earned (T2.2.2)."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    message: Optional[str] = None
    redirect_url: Optional[str] = None
    # the public link token of the form to send the respondent on to (T2.11.6)
    next_form_token: Optional[str] = None


class SubmissionDraftUpdate(CleanModel):
    answers: dict[str, Any]
    # sent: replaces the picked subject (T2.5.1)
    subject: Optional[SubjectPick] = None


class SubmissionFinalize(CleanModel):
    answers: Optional[dict[str, Any]] = None
    # the form's consent notice was ticked (T2.11.10); the server stamps the time
    consent: bool = False
    # the language of the email receipt, when the form doesn't set one (T2.11.11)
    locale: Optional[Literal["en", "ar"]] = None


ReviewStatusT = Literal["in_review", "approved", "rejected"]
# what the submissions list filters reviews by: "none" is not reviewed
ReviewFilterT = Literal["none", "in_review", "approved", "rejected", "overdue"]
REVIEW_FILTERS = ("none", "in_review", "approved", "rejected", "overdue")


class ReviewRead(CleanModel):
    """A finished response's review (T2.10.13), for the form's reviewers."""
    status: Optional[ReviewStatusT] = None
    assignee_id: Optional[int] = None
    assignee_name: Optional[str] = None
    due_at: Optional[datetime] = None
    # due and still in review
    overdue: bool = False
    reviewed_at: Optional[datetime] = None
    reviewed_by: Optional[int] = None
    reason: Optional[str] = None
    # an unfinished workflow with an approval holds the response: its status
    # can't be changed by hand
    by_workflow: bool = False


class DecisionRead(CleanModel):
    """What came of a response, for whoever sent it: from its review and its
    workflows. No name of who decided."""
    status: Literal["pending", "approved", "rejected"]
    # why it was rejected, in the words of whoever did
    reason: Optional[str] = None
    decided_at: Optional[datetime] = None


class ReviewUpdate(CleanModel):
    """A change to a response's review. Keys left out stay as they are; an
    assignee or due date sent as null is taken off. Assigning someone to a
    response nobody reviews yet puts it in review."""
    status: Optional[ReviewStatusT] = None
    assignee_id: Optional[int] = Field(default=None, gt=0)
    due_at: Optional[datetime] = None
    # needed to reject; kept with a reopening too
    reason: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("due_at")
    @classmethod
    def _aware(cls, v):
        if v is not None and v.tzinfo is None:
            raise ValueError("due_at needs a time zone (e.g. 2026-12-10T17:00:00Z)")
        return v

    @field_validator("reason")
    @classmethod
    def _blank_is_none(cls, v):
        return v.strip() or None if v is not None else None


class SubmissionRead(CleanModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    form_id: int
    # the published version answered
    form_version_id: Optional[int] = None
    status: SubmissionStatusT
    form_name: Optional[str] = None
    started_at: datetime
    expires_at: Optional[datetime]
    submitted_at: Optional[datetime]
    attempt_number: int
    results_revealed: bool
    score: Optional[float]
    customer_id: Optional[int]
    user_id: Optional[int]
    submitter_name: Optional[str] = None
    # E2.2: the respondent may change it until then (owners only)
    editable_until: Optional[datetime] = None
    edited_at: Optional[datetime] = None
    # when the form's consent notice was accepted, if it has one (T2.11.10)
    consent_accepted_at: Optional[datetime] = None
    # the ending screen, on the response to submit only
    ending: Optional[EndingRead] = None
    # on an anonymous form nobody's id is stored
    anonymous: bool = False
    # who and which branch it is about (T2.5.1); source "link" or "picked"
    subject_employee_id: Optional[int] = None
    subject_unit_id: Optional[int] = None
    subject_source: Optional[str] = None
    subject_employee_name: Optional[str] = None
    subject_unit_name: Optional[str] = None
    # the score means something; an unscored questionnaire's is 0 (T2.7.7)
    scored: bool = False
    # its review (T2.10.13), for the form's reviewers only
    review: Optional[ReviewRead] = None
    # what came of it, for its sender only; never on an anonymous response
    decision: Optional[DecisionRead] = None


class SubmissionDetailField(CleanModel):
    """A form field as exposed in a submission detail; sensitive bits are
    optional and only filled by the service when the caller is allowed to see
    them (reveal-gated)."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    order: int
    type: str
    is_required: bool
    score_weight: float
    question: Optional[str] = None
    options: Optional[list[str]] = None
    right_answer: Optional[str] = None
    # a short answer's accepted answers (T2.10.5), shown with the key
    accepted_answers: Optional[list[str]] = None
    # an explanation per option (T2.11.17), shown with the key, never before submitting
    feedback: Optional[dict[str, str]] = None
    help_text: Optional[str] = None
    # what the answer means: scale range, grid rows and columns, images
    config: Optional[dict[str, Any]] = None
    # on a section the respondent's branching path skipped (finalized
    # submissions only): the question was never shown, not left unanswered
    skipped: bool = False
    # how it is graded on a scored form: "key", "points" or "manual" (by a
    # grader); None when it isn't (E2.4)
    grading: Optional[Literal["key", "points", "manual"]] = None


class SubmissionDetailSection(CleanModel):
    id: int
    title: str


class SubmissionContact(CleanModel):
    email: str
    first_name: str
    last_name: str
    phone: Optional[str] = None


class SubmissionDetail(SubmissionRead):
    # public submissions: the contact details as given with this submission
    contact: Optional[SubmissionContact] = None
    # pickers' answers (by field id): what each one shows (T2.10.10)
    lookup_labels: dict[str, str] = {}
    # values from the prefilled link (reviewers only)
    hidden_fields: Optional[dict[str, Any]] = None
    answers: Optional[dict[str, Any]] = None
    # how the score was reached: section scores and points per question
    # (reveal-gated like the score)
    scores: Optional[dict[str, Any]] = None
    # what graders entered (T2.4.6): {"questions": {field id: {"points",
    # "comment"}}}, plus who and when and the "override" for reviewers
    grading: Optional[dict[str, Any]] = None
    # the caller reviews the form's responses (T2.7.6)
    can_review: bool = False
    # from starting to submitting; None when it wasn't timed
    duration_seconds: Optional[int] = None
    # the caller may grade it by hand (PUT /submissions/{id}/grading)
    can_grade: bool = False
    fields: list[SubmissionDetailField] = []
    # the form's sections in order, when the questions are shown
    sections: list[SubmissionDetailSection] = []
    # links to the images the questions use, by file id
    media: dict[str, str] = {}


class RespondentField(CleanModel):
    """A question as the respondent sees it: no correct answer, no grading."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    question: str
    type: str
    options: Optional[list[str]] = None
    order: int
    help_text: Optional[str] = None
    is_required: bool
    section_id: Optional[int] = None
    # what rules call the question, and the rule that shows it (E2.3)
    key: Optional[str] = None
    visible_if: Optional[Any] = None
    config: Optional[dict[str, Any]] = None

    @field_validator("config")
    @classmethod
    def _declared_keys_only(cls, v, info):
        return respondent_config(info.data.get("type"), v)


class RespondentConsent(CleanModel):
    """The notice to tick before answering (T2.11.10)."""
    text: str
    required: bool = True


class RespondentSection(CleanModel):
    # only what paging needs; score weights stay with the reviewers
    id: int
    title: str
    description: Optional[str] = None
    order: int = 0
    next_section_id: Optional[SectionTarget] = None
    # tried in order after the section (old branching comes as routes too);
    # filled in by forms.logic.for_respondent
    routes: list[dict[str, Any]] = []

    @field_validator("routes", mode="before")
    @classmethod
    def _none_is_empty(cls, v):
        return v or []


class RespondentForm(CleanModel):
    """The form a respondent is filling in, served through their own
    in-progress submission so questions can't be read before starting."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    description: Optional[str] = None
    type: str
    time_limit_minutes: Optional[int] = None
    max_attempts: Optional[int] = None
    fields: list[RespondentField] = []
    sections: Optional[list[RespondentSection]] = None
    theme: Optional[FormTheme] = None
    # links to the images the questions and the theme use, by file id
    media: dict[str, str] = {}
    # who the form is from: the organisation's name, logo and colours (T2.10.16)
    brand: Optional[RespondentBrand] = None
    # E2.2: filled in from the form's settings by respondent_extras
    show_progress: bool = False
    hide_question_numbers: bool = False
    # a notice to tick before answering, and whether a copy of the answers is
    # emailed (T2.11.10, T2.11.11)
    consent: Optional[RespondentConsent] = None
    email_receipt: bool = False
    # one question per screen (T2.10.12)
    layout: str = "classic"
    anonymous: bool = False
    # the prefilled link's hidden values that the form's rules read (E2.3)
    hidden: dict[str, Any] = {}
    # the signed-in respondent's unit and role ids, from their token, when the
    # rules read them (T2.11.13)
    respondent: dict[str, int] = {}
    # who and which branch the response is about, when the form asks (T2.5.1)
    subject: Optional[RespondentSubject] = None
    # what was saved so far, or a prefilled link's starting answers (only the
    # respondent gets this view)
    answers: dict[str, Any] = {}
    # how long a response can be changed after submitting, if at all
    edit_window_minutes: Optional[int] = None

    @field_validator("theme", mode="before")
    @classmethod
    def _stored_theme(cls, v):
        return _theme_or_none(v)
