"""What is sent to the model, as plain data: built from the database before
the model is called, so no session is held open while it thinks."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Upload:
    name: str
    content_type: str
    # images and PDFs go as they are; text files as text
    data: Optional[bytes] = None
    text: Optional[str] = None

    @property
    def readable(self) -> bool:
        return self.data is not None or self.text is not None


@dataclass
class Question:
    id: int
    type: str
    question: str
    max_points: float
    help_text: Optional[str] = None
    # the author's reference answer or marking guide, and accepted answers
    reference: Optional[str] = None
    accepted: list[str] = field(default_factory=list)
    answer: Optional[str] = None
    uploads: list[Upload] = field(default_factory=list)


@dataclass
class Material:
    form_name: str
    language: str
    questions: list[Question]
