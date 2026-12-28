"""M3 check, E8 and E9: the grading model loads when a process starts, AI and
ready-made dashboards have limits, and neither the log nor a database error
shows a value. Also what Celery's side of the health page writes down."""

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db as database
import main
from common.services.text_scoring import embeddings
from config import AIEnv, GradingEnv
from modules.ai.chatbot.form import controller as form_ai
from modules.ai.errors import ai_unavailable
from modules.dashboards import controller as dashboards
from modules.dashboards import route as dashboards_route
from tests.conftest import employee_token

ROOT = Path(database.__file__).parent


def run(*command: str, **env) -> str:
    """In a process of its own, as these happen on import: what it printed and logged."""
    done = subprocess.run(
        [sys.executable, "-X", "utf8", *command], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        timeout=120, env={
            **os.environ, "DATABASE_URL": "postgresql://nobody@127.0.0.1:1/none", "REDIS_URL": "memory://",
            "JWT_SECRET": "a-long-and-private-secret-of-this-server", "COOKIE_SECURE": "false",
            "LOG_LOCAL_VARIABLES": "false", **env,
        },
    )
    assert done.returncode == 0, done.stderr
    return re.sub(chr(27) + r"\[\d+m", "", done.stdout + done.stderr)  # without the colours


# --- E8: the grading model ------------------------------------------------------------------


@pytest.fixture
def model(monkeypatch):
    """A model that takes 0.2 s to load; `model.builds` says how often it was."""
    for name, value in {"_model": None, "_loader": None, "_failed_at": None, "_asked_at": None}.items():
        monkeypatch.setattr(embeddings, name, value)

    class Model:
        builds = 0

        def __call__(self):
            Model.builds += 1
            time.sleep(0.2)
            return "the model"

    monkeypatch.setattr(embeddings, "_build", Model())
    monkeypatch.setattr(GradingEnv, "GRADING_MODEL_ENABLED", True)
    monkeypatch.setattr(GradingEnv, "GRADING_MODEL_PRELOAD_DELAY_SECONDS", 0.05)
    yield Model
    for thread in threading.enumerate():
        if thread.name == "grading-model" or isinstance(thread, threading.Timer):
            thread.join(5)


def until(ready):
    ends = time.monotonic() + 5
    while not ready():
        assert time.monotonic() < ends
        time.sleep(0.01)


def test_it_loads_in_the_background_once(model):
    began = time.monotonic()
    embeddings.preload()
    embeddings.preload()
    assert time.monotonic() - began < 0.05 and embeddings.state() == "not_loaded"  # the start isn't held up
    until(lambda: embeddings.state() == "loading")
    until(lambda: embeddings.state() == "ready")
    time.sleep(0.1)
    assert model.builds == 1 and embeddings._get() == "the model"


def test_an_answer_that_comes_meanwhile_waits_as_long_as_any(model, monkeypatch):
    """Counted from when it came, not from when the load began."""
    monkeypatch.setattr(GradingEnv, "GRADING_MODEL_WAIT_SECONDS", 0.15)
    embeddings.preload()
    until(lambda: embeddings.state() == "loading")
    time.sleep(0.1)
    assert embeddings._get() == "the model"


@pytest.mark.parametrize("name, value", [
    ("GRADING_MODEL_ENABLED", False), ("GRADING_MODEL_PRELOAD_DELAY_SECONDS", -1.0),
])
def test_it_is_not_loaded_when_switched_off(model, monkeypatch, name, value):
    monkeypatch.setattr(GradingEnv, name, value)
    embeddings.preload()
    time.sleep(0.15)
    assert model.builds == 0
    assert embeddings.state() == ("off" if name == "GRADING_MODEL_ENABLED" else "not_loaded")


def test_one_that_fails_says_so_and_breaks_nothing(model, monkeypatch):
    monkeypatch.setattr(embeddings, "_build", lambda: (_ for _ in ()).throw(OSError("no network")))
    embeddings.preload()
    until(lambda: embeddings.state() == "failed")


def test_a_load_that_never_ends_is_stuck(model, monkeypatch):
    embeddings._start()
    monkeypatch.setattr(embeddings, "_started_at", time.monotonic() - 301)
    assert embeddings.state() == "stuck"


def test_the_api_loads_it_when_it_starts_and_not_before(monkeypatch):
    class Engine:
        def connect(self):
            return self

        __enter__ = connect

        def __exit__(self, *exc):
            return False

        def execute(self, statement):
            return None

    started = []
    monkeypatch.setattr(main, "engine", Engine())
    monkeypatch.setattr(embeddings, "preload", lambda: started.append(1))
    TestClient(main.app).get("/")  # as the tests use it: the app isn't started
    assert started == []
    with TestClient(main.app):
        assert started == [1]


def test_a_command_does_not_load_it():
    assert "loaded" not in run(
        "-c",
        "from common.services.text_scoring import embeddings\n"
        "embeddings.preload = lambda: print('loaded')\n"
        "import scripts, common.worker.registry",
    )


# --- Celery's side: Beat, the worker, and the model ---------------------------------------------

CELERY = """
from common.services.text_scoring import embeddings
from common.worker import heartbeat
heard = []
heartbeat.scheduler_came = lambda: heard.append("beat")
heartbeat.worker_alive = lambda: heard.append("worker")
embeddings.preload = lambda: heard.append("model")
from celery.signals import worker_process_init
from common.worker.celery_app import celery_app as app
from common.worker import tasks
entry = app.conf.beat_schedule[heartbeat.WORKER]
"""


def test_what_beat_and_the_worker_write_down():
    out = run("-c", CELERY + """
print(entry["task"], entry["schedule"], entry["options"], entry["task"] in app.tasks)
app.send_task("jobs.ping"); print("another job", heard)
app.send_task(entry["task"], **entry["options"]); print("sent", heard)
app.tasks[entry["task"]].apply(); print("taken", heard)
worker_process_init.send(sender=None); print("process", heard)
""")
    assert "jobs.heartbeat 60.0 {'expires': 60} True" in out
    assert "another job []" in out and "sent ['beat']" in out
    assert "taken ['beat', 'worker']" in out and "process ['beat', 'worker', 'model']" in out


# --- E9: limits ------------------------------------------------------------------------------------


@pytest.fixture
def ai(monkeypatch):
    asked = []

    async def answer(*, payload, employee):
        asked.append(employee.id)
        raise ai_unavailable()

    monkeypatch.setattr(form_ai, "generate_form", answer)
    monkeypatch.setattr(form_ai, "review_form", answer)
    return asked


@pytest.mark.parametrize("path, body, setting", [
    ("/ai/forms/generate", {"prompt": "A delivery survey"}, "AI_FORM_GENERATIONS_PER_MINUTE"),
    ("/ai/forms/review", {"questions": [{"key": "a", "type": "text", "question": "How was it?"}]},
     "AI_FORM_REVIEWS_PER_MINUTE"),
])
def test_asking_the_ai_is_limited_per_person(client, ai, monkeypatch, path, body, setting):
    assert 0 < getattr(AIEnv, setting) <= 10
    monkeypatch.setattr(AIEnv, setting, 2)

    def ask(id, permissions=("forms:create",)):
        return client.post(path, headers=employee_token(id=id, permissions=list(permissions)), json=body)

    for _ in range(3):
        assert ask(3, permissions=()).status_code == 403  # refused, and not counted
    first = [ask(1) for _ in range(3)]
    assert [r.status_code for r in first] == [503, 503, 429]
    assert first[2].json()["error"] == "rate_limited" and int(first[2].headers["Retry-After"]) > 0
    assert ask(2).status_code == 503  # everybody has their own
    assert ai == [1, 1, 2]


def test_a_ready_made_dashboard_counts_as_a_chart_query(client, monkeypatch):
    asked = []

    def answer(db, *args, **kwargs):
        asked.append(1)
        from common.errors import AppError
        raise AppError(404, "dashboards.source_not_found")

    monkeypatch.setattr(dashboards_route, "QUERIES_PER_MINUTE", 2)
    monkeypatch.setattr(dashboards, "get_ready_made", answer)
    headers = employee_token(permissions=["dashboards:read"])
    codes = [client.get("/dashboards/ready-made/7", headers=headers).status_code for _ in range(3)]
    assert codes == [404, 404, 429] and len(asked) == 2
    res = client.post("/dashboards/query", headers=headers, json={
        "query": {"source": {"form_id": 7}, "measures": [{"kind": "count"}]}})
    assert res.status_code in (422, 429)  # the same count


# --- E9: what an error shows ---------------------------------------------------------------------------


def test_a_database_error_names_no_value():
    assert database.engine.hide_parameters and database.system_engine.hide_parameters


FAILS = """
import sys
sys.path.insert(0, sys.argv[1])
import db
from loguru import logger
def grade(answer):
    return answer + 0
try:
    grade("what a " + "respondent wrote")
except TypeError:
    logger.exception("it failed")
"""


@pytest.fixture
def fails(tmp_path):
    # a file, as loguru shows the variables of lines it can read
    path = tmp_path / "fails.py"
    path.write_text(FAILS, encoding="utf-8")
    return str(path), str(ROOT)


def test_the_log_shows_no_variable(fails):
    out = run(*fails)
    assert out.count("it failed") == 1 and "TypeError" in out and "return answer + 0" in out
    assert "what a respondent wrote" not in out


@pytest.mark.parametrize("production, shown", [("false", True), ("true", False)])
def test_a_developer_may_ask_for_them_and_production_may_not(fails, production, shown):
    out = run(*fails, LOG_LOCAL_VARIABLES="true", COOKIE_SECURE=production)
    assert ("what a respondent wrote" in out) is shown
