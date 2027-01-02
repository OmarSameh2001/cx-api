"""Message templates, in English and Arabic (T1.9.4).

A notification stores only its template key and parameters; the words are
rendered when it is read (in the reader's language) or sent. So a fixed
translation shows up on old notifications too, and nothing is stored twice.

Each template has, per language:
  title    the bell's headline, the email subject and the SMS/WhatsApp text
  body     the longer text (in-app list, email body)
Placeholders are {name}; a missing parameter renders as nothing, and a
{channel} parameter (in_app, email...) shows as that channel's name in the
reader's language, as {run_error}, the code of why a workflow stopped, does in
words (i18n's workflow_errors). To add a template, add an entry here with both languages.
"""

import html
import string
from dataclasses import dataclass
from typing import Any, Mapping

from common import i18n

LOCALES = ("en", "ar")
RTL = {"ar"}


@dataclass(frozen=True)
class Text:
    title: str
    body: str


TEMPLATES: dict[str, dict[str, Text]] = {
    # sent from the notification settings to check a channel works
    "system.test": {
        "en": Text("Test notification", "This is a test from {app}. If you can read it, {channel} notifications work."),
        "ar": Text("إشعار تجريبي", "هذه رسالة تجريبية من {app}. إذا وصلتك، فإشعارات {channel} تعمل."),
    },
    # free text written by a person or a workflow step
    "system.message": {
        "en": Text("{title}", "{body}"),
        "ar": Text("{title}", "{body}"),
    },
    # to the platform admins when background jobs stop (modules/jobs/health.py)
    "system.worker_late": {
        "en": Text(
            "{app}: background jobs are not running",
            "The job that sends workflow reminders and escalations has not finished for {minutes} minutes, so the "
            "background worker may be down. Reminders, escalations and messages can be late until it runs again. "
            "Please check the worker.",
        ),
        "ar": Text(
            "{app}: المهام الخلفية متوقفة",
            "لم تكتمل المهمة التي ترسل تذكيرات سير العمل وتصعيداته منذ {minutes} دقيقة، وقد يكون عامل المهام الخلفية "
            "متوقفًا. قد تتأخر التذكيرات والتصعيدات والرسائل حتى يعود إلى العمل. يرجى التحقق منه.",
        ),
    },
    "submission.received": {
        "en": Text("New response to {form}", "{respondent} answered {form}."),
        "ar": Text("رد جديد على {form}", "قام {respondent} بالإجابة على {form}."),
    },
    # an anonymous form's response: nobody to name
    "submission.received_anonymous": {
        "en": Text("New response to {form}", "Someone answered {form}. The form is anonymous."),
        "ar": Text("رد جديد على {form}", "أجاب أحدهم على {form}. هذا النموذج بدون أسماء."),
    },
    # a response to review (T2.10.13); {due} is a date, or "no due date"
    "submission.review_assigned": {
        "en": Text("Response to review: {form}", "You were asked to review a response to {form}. Due: {due}."),
        "ar": Text("رد للمراجعة: {form}", "طُلب منك مراجعة رد على {form}. الموعد: {due}."),
    },
    "form.assigned": {
        "en": Text("New form to answer: {form}", "{form} was assigned to you. Please answer it by {due}."),
        "ar": Text("نموذج جديد للإجابة: {form}", "تم إسناد {form} إليك. يرجى الإجابة عليه قبل {due}."),
    },
    # a customer's personal link to a form (T2.6.2); {message} is the sender's
    # note (ending in a blank line) or nothing
    "form.invitation": {
        "en": Text(
            "{organisation}: {form}",
            "Hello {name},\n\n{message}{organisation} would like your answers to {form}. "
            "The link is yours alone: please don't forward it.",
        ),
        "ar": Text(
            "{organisation}: {form}",
            "مرحبًا {name}،\n\n{message}تودّ {organisation} معرفة إجاباتك على {form}. "
            "هذا الرابط خاص بك وحدك، يرجى عدم مشاركته.",
        ),
    },
    "form.invitation_due": {
        "en": Text(
            "{organisation}: {form}",
            "Hello {name},\n\n{message}{organisation} would like your answers to {form} by {due}. "
            "The link is yours alone: please don't forward it.",
        ),
        "ar": Text(
            "{organisation}: {form}",
            "مرحبًا {name}،\n\n{message}تودّ {organisation} معرفة إجاباتك على {form} قبل {due}. "
            "هذا الرابط خاص بك وحدك، يرجى عدم مشاركته.",
        ),
    },
    # a copy of a respondent's answers (T2.11.11); {answers} is one
    # "question: answer" line per answered question
    "form.receipt": {
        "en": Text(
            "{organisation}: your answers to {form}",
            "Hello {name},\n\nThank you for answering {form}. Here is a copy of your answers:\n\n{answers}",
        ),
        "ar": Text(
            "{organisation}: إجاباتك على {form}",
            "مرحبًا {name}،\n\nشكرًا لإجابتك على {form}. هذه نسخة من إجاباتك:\n\n{answers}",
        ),
    },
    # a dashboard sent on a schedule (T4.9.4): a link, never its numbers
    "dashboard.snapshot": {
        "en": Text("Dashboard: {dashboard}", "A new snapshot of {dashboard} is ready. It shows what you may see of it, and opens only for you."),
        "ar": Text("لوحة المعلومات: {dashboard}", "لقطة جديدة من {dashboard} جاهزة. تعرض ما يحق لك رؤيته منها، ولا تُفتح إلا لك."),
    },
    "task.assigned": {
        "en": Text("New task: {task}", "{task} was assigned to you. It is due {due}."),
        "ar": Text("مهمة جديدة: {task}", "تم إسناد المهمة {task} إليك. موعد التسليم {due}."),
    },
    # a way into someone's account was added or removed (E1.11)
    "security.identity_linked": {
        "en": Text(
            "{provider} sign-in added",
            "A {provider} account ({email}) can now be used to sign in to your account. "
            "If this wasn't you, remove it from your profile and change your password.",
        ),
        "ar": Text(
            "تمت إضافة تسجيل الدخول عبر {provider}",
            "أصبح بإمكان حساب {provider} ({email}) تسجيل الدخول إلى حسابك. "
            "إذا لم تكن أنت من قام بذلك، فأزله من ملفك الشخصي وغيّر كلمة المرور.",
        ),
    },
    "security.identity_unlinked": {
        "en": Text(
            "{provider} sign-in removed",
            "Your {provider} account can no longer be used to sign in. If this wasn't you, change your password.",
        ),
        "ar": Text(
            "تمت إزالة تسجيل الدخول عبر {provider}",
            "لم يعد بإمكان حساب {provider} تسجيل الدخول إلى حسابك. إذا لم تكن أنت من قام بذلك، فغيّر كلمة المرور.",
        ),
    },
    # password reset and change (modules/passwords); {minutes} is how long the link works
    "password.reset": {
        "en": Text(
            "Reset your password",
            "Hello {name},\n\nWe received a request to reset your password. Use the link below to choose a new one. "
            "It works once and expires in {minutes} minutes. If you didn't ask for this, ignore this email: "
            "your password stays as it is.",
        ),
        "ar": Text(
            "إعادة تعيين كلمة المرور",
            "مرحبًا {name}،\n\nوصلنا طلب لإعادة تعيين كلمة المرور. استخدم الرابط أدناه لاختيار كلمة مرور جديدة. "
            "يعمل الرابط مرة واحدة وتنتهي صلاحيته خلال {minutes} دقيقة. إذا لم تطلب ذلك فتجاهل هذه الرسالة، "
            "وستبقى كلمة مرورك كما هي.",
        ),
    },
    "password.changed": {
        "en": Text(
            "Your password was changed",
            "Hello {name},\n\nThe password of your account was just changed and you were signed out of your other "
            "devices. If this wasn't you, reset your password now and tell your administrator.",
        ),
        "ar": Text(
            "تم تغيير كلمة المرور",
            "مرحبًا {name}،\n\nتم تغيير كلمة مرور حسابك للتو وتم تسجيل خروجك من أجهزتك الأخرى. "
            "إذا لم تكن أنت من فعل ذلك، فأعد تعيين كلمة المرور الآن وأبلغ مسؤولك.",
        ),
    },
    "task.overdue": {
        "en": Text("Overdue: {task}", "{task} was due {due} and is not done yet."),
        "ar": Text("متأخرة: {task}", "كان موعد المهمة {task} في {due} ولم تُنجز بعد."),
    },
    # what a workflow tells people by itself (workflows/messages.py). {step} is
    # the step's name; {due} is a date and time in the organisation's timezone.
    # Also posted on Slack and Teams, so none of them says "you" unless it only
    # goes to one person
    "workflow.approval": {
        "en": Text("Approval needed: {step}", "A response to {form} is waiting for a decision."),
        "ar": Text("موافقة مطلوبة: {step}", "هناك رد على {form} بانتظار القرار."),
    },
    "workflow.approval_due": {
        "en": Text("Approval needed: {step}", "A response to {form} is waiting for a decision. It is due by {due}."),
        "ar": Text("موافقة مطلوبة: {step}", "هناك رد على {form} بانتظار القرار. آخر موعد للبتّ فيه: {due}."),
    },
    "workflow.task": {
        "en": Text("New task: {step}", "A response to {form} needs this to be done."),
        "ar": Text("مهمة جديدة: {step}", "هناك مهمة مطلوبة بخصوص رد على {form}."),
    },
    "workflow.task_due": {
        "en": Text("New task: {step}", "A response to {form} needs this to be done. It is due by {due}."),
        "ar": Text("مهمة جديدة: {step}", "هناك مهمة مطلوبة بخصوص رد على {form}. آخر موعد لإنجازها: {due}."),
    },
    # to whoever sent the response, who changes it and sends it again
    "workflow.returned": {
        "en": Text(
            "Changes needed: {form}",
            "The response to {form} was sent back and needs changes. Open it to see why, change it and send it again.",
        ),
        "ar": Text(
            "مطلوب تعديل: {form}",
            "أُعيد الرد على {form} لأنه يحتاج إلى تعديل. افتحه لمعرفة السبب، ثم عدّله وأرسله من جديد.",
        ),
    },
    # another form to fill in; {form} is the one the workflow is about
    "workflow.form": {
        "en": Text("Form to fill in: {step}", "A response to {form} needs another form to be filled in."),
        "ar": Text("نموذج مطلوب تعبئته: {step}", "هناك رد على {form} يحتاج إلى تعبئة نموذج آخر."),
    },
    "workflow.form_due": {
        "en": Text(
            "Form to fill in: {step}", "A response to {form} needs another form to be filled in. It is due by {due}.",
        ),
        "ar": Text(
            "نموذج مطلوب تعبئته: {step}", "هناك رد على {form} يحتاج إلى تعبئة نموذج آخر. آخر موعد لإرساله: {due}.",
        ),
    },
    # to the organisation's admins (engine.stop)
    "workflow.stopped": {
        "en": Text(
            "Workflow stopped: {workflow}",
            "A run stopped at the step \"{step}\" and needs somebody to look at it. {run_error}.",
        ),
        "ar": Text(
            "توقف سير العمل: {workflow}",
            "توقفت إحدى مرات تشغيل سير العمل عند الخطوة \"{step}\" وتحتاج إلى من يراجعها. {run_error}.",
        ),
    },
    # a delegation (E4.2): to who gets the tasks, and to whose they are when an
    # admin set it. The times are in the organisation's timezone
    "delegation.received": {
        "en": Text(
            "You have the tasks of {employee}",
            "New workflow tasks of {employee} come to you from {from} until {until}. Some can stay with them. "
            "Those you haven't finished by then go back.",
        ),
        "ar": Text(
            "أُسندت إليك مهام {employee}",
            "ستصلك مهام سير العمل الجديدة الخاصة بـ {employee} من {from} حتى {until}، وقد يبقى بعضها لديه. "
            "وما لم يُنجز منها حتى ذلك الوقت يعود إلى صاحبه.",
        ),
    },
    "delegation.set_for_you": {
        "en": Text(
            "{delegate} gets your tasks",
            "An admin arranged that {delegate} gets your new workflow tasks from {from} until {until}. "
            "You can end this earlier.",
        ),
        "ar": Text(
            "ستصل مهامك إلى {delegate}",
            "رتّب أحد المسؤولين أن تصل مهام سير العمل الجديدة الخاصة بك إلى {delegate} من {from} حتى {until}. "
            "يمكنك إنهاء ذلك قبل موعده.",
        ),
    },
    "workflow.reminder": {
        "en": Text("Reminder: {step}", "A response to {form} is still waiting for this step. It is due by {due}."),
        "ar": Text("تذكير: {step}", "ما زال هناك رد على {form} بانتظار هذه الخطوة. آخر موعد: {due}."),
    },
    "workflow.overdue": {
        "en": Text("Overdue: {step}", "This step for a response to {form} was due by {due} and is not done yet."),
        "ar": Text("متأخرة: {step}", "كان آخر موعد لهذه الخطوة الخاصة برد على {form} هو {due} ولم تُنجز بعد."),
    },
    # an overdue step, to those who should know of it
    "workflow.escalated": {
        "en": Text(
            "Escalation: {step} is overdue",
            "This step for a response to {form} was due by {due} and is not done yet. Please follow it up.",
        ),
        "ar": Text(
            "تصعيد: تأخرت الخطوة {step}",
            "كان آخر موعد لهذه الخطوة الخاصة برد على {form} هو {due} ولم تُنجز بعد. يرجى متابعتها.",
        ),
    },
    # to the head of the unit, who has it now
    "workflow.escalated_to_you": {
        "en": Text(
            "Escalated to you: {step}",
            "This step for a response to {form} was due by {due} and was not done in time, so it is yours now.",
        ),
        "ar": Text(
            "أُحيلت إليك: {step}",
            "كان آخر موعد لهذه الخطوة الخاصة برد على {form} هو {due} ولم تُنجز في وقتها، لذلك أُسندت إليك.",
        ),
    },
    # to whoever sent the response, at the end
    "workflow.approved": {
        "en": Text("Approved: {form}", "The response to {form} was approved."),
        "ar": Text("تمت الموافقة: {form}", "تمت الموافقة على الرد على {form}."),
    },
    "workflow.rejected": {
        "en": Text("Not approved: {form}", "The response to {form} was not approved."),
        "ar": Text("لم تتم الموافقة: {form}", "لم تتم الموافقة على الرد على {form}."),
    },
    # the same with what the approver wrote: to the sender alone, never to a channel
    "workflow.rejected_because": {
        "en": Text("Not approved: {form}", "The response to {form} was not approved.\n\nReason: {reason}"),
        "ar": Text("لم تتم الموافقة: {form}", "لم تتم الموافقة على الرد على {form}.\n\nالسبب: {reason}"),
    },
}

CHANNEL_NAMES = {
    "en": {"in_app": "in-app", "email": "email", "sms": "SMS", "whatsapp": "WhatsApp", "slack": "Slack", "teams": "Teams"},
    "ar": {"in_app": "داخل التطبيق", "email": "البريد الإلكتروني", "sms": "الرسائل النصية",
           "whatsapp": "واتساب", "slack": "سلاك",
           "teams": "تيمز"},
}


def _fill(text: str, params: Mapping[str, Any]) -> str:
    # only {name} placeholders; attribute and index lookups ({a.b}, {a[0]})
    # are not allowed, so parameters can't reach into objects
    out = []
    for literal, field, _spec, _conversion in string.Formatter().parse(text):
        out.append(literal)
        if field is not None:
            if not field.isidentifier():
                raise ValueError(f"bad placeholder {{{field}}}")
            out.append(str(params.get(field, "")))
    return "".join(out)


def exists(key: str) -> bool:
    return key in TEMPLATES


def locale_or_default(locale: str | None, default: str) -> str:
    if locale:
        short = locale.split("-")[0].split("_")[0].lower()
        if short in LOCALES:
            return short
    return default


def render(key: str, params: Mapping[str, Any] | None, locale: str) -> Text:
    """The template's words in `locale` (English when it has none), filled in."""
    texts = TEMPLATES.get(key)
    if texts is None:
        return Text(key, "")
    text = texts.get(locale) or texts["en"]
    values = {k: v for k, v in (params or {}).items() if v is not None}
    if "channel" in values:
        names = CHANNEL_NAMES.get(locale) or CHANNEL_NAMES["en"]
        values["channel"] = names.get(str(values["channel"]), values["channel"])
    if "run_error" in values:
        values["run_error"] = i18n.t(f"workflow_errors.{values['run_error']}", locale)
    return Text(_fill(text.title, values).strip(), _fill(text.body, values).strip())


def email_html(text: Text, *, locale: str, link: str | None, app_name: str) -> str:
    """A plain, inline-styled email (mail clients ignore stylesheets),
    right-to-left for Arabic."""
    direction = "rtl" if locale in RTL else "ltr"
    align = "right" if direction == "rtl" else "left"
    button = ""
    if link:
        label = "فتح" if locale == "ar" else "Open"
        button = (
            f'<p style="margin:24px 0 0"><a href="{html.escape(link, quote=True)}" '
            f'style="background:#2563eb;color:#ffffff;padding:10px 18px;border-radius:6px;'
            f'text-decoration:none;display:inline-block">{label}</a></p>'
        )
    body = "<br>".join(html.escape(line) for line in text.body.splitlines())
    return (
        f'<!doctype html><html lang="{locale}" dir="{direction}"><body style="margin:0;padding:24px;'
        f'background:#f1f5f9;font-family:Arial,Helvetica,sans-serif;color:#0f172a">'
        f'<div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;'
        f'border-radius:8px;padding:24px;text-align:{align}">'
        f'<h1 style="font-size:18px;margin:0 0 12px">{html.escape(text.title)}</h1>'
        f'<p style="font-size:14px;line-height:1.6;margin:0">{body}</p>{button}'
        f'<p style="font-size:12px;color:#64748b;margin:24px 0 0">{html.escape(app_name)}</p>'
        f"</div></body></html>"
    )


def plain_text(text: Text, *, link: str | None) -> str:
    return "\n\n".join(p for p in (text.title, text.body, link) if p)


def short_text(text: Text, *, link: str | None) -> str:
    """For SMS and WhatsApp: the headline, the body and the link, kept short."""
    parts = [text.title]
    if text.body and text.body != text.title:
        parts.append(text.body)
    # a long body is cut, never the link
    end = f"\n{link}" if link else ""
    return "\n".join(parts)[:900 - len(end)] + end
