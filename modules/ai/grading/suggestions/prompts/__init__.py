import base64
import json

from langchain_core.messages import HumanMessage, SystemMessage

from modules.ai.prompts.loader import PromptDir

from ..material import Material, Question


prompts = PromptDir(__file__)

# sent as pictures or documents; text files are sent as text
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
DOCUMENT_TYPES = {"application/pdf"}


def _described(q: Question) -> dict:
    data = {
        "id": q.id,
        "type": q.type,
        "question": q.question,
        "max_points": q.max_points,
        "help_text": q.help_text,
        "reference": q.reference,
        "accepted": q.accepted or None,
        "answer": q.answer,
        "uploads": [
            {"name": u.name, "type": u.content_type, "readable": u.readable,
             **({"text": u.text} if u.text is not None else {})}
            for u in q.uploads
        ] or None,
    }
    return {k: v for k, v in data.items() if v not in (None, "", [])}


def _file_blocks(material: Material) -> list[dict]:
    blocks: list[dict] = []
    for q in material.questions:
        for index, upload in enumerate(q.uploads, start=1):
            if upload.data is None:
                continue
            kind = "image" if upload.content_type in IMAGE_TYPES else "file"
            blocks.append({"type": "text", "text": f"Question {q.id}, upload {index}: {upload.name}"})
            blocks.append({
                "type": kind,
                "base64": base64.b64encode(upload.data).decode("ascii"),
                "mime_type": upload.content_type,
                **({"filename": upload.name} if kind == "file" else {}),
            })
    return blocks


def build_messages(material: Material) -> list:
    """The questions and answers as JSON, then the uploads the model can read."""
    text = prompts.render(
        "user",
        form_name=material.form_name,
        language=material.language,
        questions=json.dumps([_described(q) for q in material.questions], ensure_ascii=False, indent=1),
    )
    files = _file_blocks(material)
    content = [{"type": "text", "text": text}, *files] if files else text
    return [SystemMessage(content=prompts.render("system")), HumanMessage(content=content)]
