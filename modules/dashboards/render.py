"""Draws a dashboard with headless Chromium (T4.9.2).

The browser opens the app's own print page, so the file is what the person sees.
It is never signed in and holds no token: what the page asks of the API is
answered here, by the same routes, for the person the file is for. Only what
that page reads is answered. Apart from those, it reaches the app's own address
and nothing else.
"""

import re
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from common.errors import http_exception_handler, validation_exception_handler
from config import DashboardsEnv, NotificationsEnv
from db import get_db, organisation_session
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

WIDTH = 1280
# what Chromium draws in one piece, and how tall a PDF page may be
MOST_HEIGHT = 16_000
SHARP_HEIGHT = 8_000
MOST_BYTES = 15_000_000
LOCALE_COOKIE = "NEXT_LOCALE"
_SENT = ("accept", "accept-language", "content-type")
_SETTLED = """() => document.querySelector('[data-print="failed"]') ? 'failed'
  : document.querySelector('[data-print="ready"]')
    && !document.querySelector('[aria-busy="true"], [data-loading]') ? 'ready' : null"""


class RenderFailed(Exception):
    pass


def _reads(dashboard_id: int) -> list[tuple[str, re.Pattern[str]]]:
    return [
        ("GET", re.compile(rf"/dashboards/{dashboard_id}")),
        ("GET", re.compile(rf"/dashboards/{dashboard_id}/broken")),
        ("GET", re.compile(r"/dashboards/sources/[a-z_]+/[0-9]+")),
        ("POST", re.compile(r"/dashboards/query")),
    ]


def api_for(employee: EmployeePrincipal) -> TestClient:
    """The dashboards' routes, for this person and in their organisation."""
    from .route import router

    def session():
        with organisation_session(employee.organisation_id) as db:
            yield db

    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.dependency_overrides[current_employee] = lambda: employee
    app.dependency_overrides[get_db] = session
    return TestClient(app, raise_server_exceptions=False)


def answerer(employee: EmployeePrincipal, dashboard_id: int, app_url: str):
    """What becomes of each request of the page (a Playwright route handler)."""
    home = urlsplit(app_url)
    reads, client = _reads(dashboard_id), api_for(employee)
    allowed = {
        "access-control-allow-origin": f"{home.scheme}://{home.netloc}", "access-control-allow-credentials": "true",
        "access-control-allow-headers": "content-type, accept-language, x-request-id",
        "access-control-allow-methods": "GET, POST",
    }

    def handle(route: Any) -> None:
        request = route.request
        to = urlsplit(request.url)
        if any(request.method == method and path.fullmatch(to.path) for method, path in reads):
            answer = client.request(
                request.method, to.path + (f"?{to.query}" if to.query else ""), content=request.post_data_buffer,
                headers={k: v for k, v in request.headers.items() if k.lower() in _SENT},
            )
            route.fulfill(
                status=answer.status_code, body=answer.content,
                headers={**allowed, "content-type": answer.headers.get("content-type", "application/json")},
            )
        elif request.method == "OPTIONS" and any(path.fullmatch(to.path) for _, path in reads):
            route.fulfill(status=204, headers=allowed)
        elif request.method == "GET" and (to.scheme, to.netloc) == (home.scheme, home.netloc):
            route.continue_()
        elif to.scheme in ("data", "blob"):
            route.continue_()
        else:
            route.abort()

    return handle


def draw(employee: EmployeePrincipal, dashboard_id: int, query: str, locale: str, format_: str) -> bytes:
    from playwright.sync_api import sync_playwright

    app_url, until = NotificationsEnv.APP_URL.rstrip("/"), time.monotonic() + DashboardsEnv.DASHBOARD_FILE_SECONDS

    def left() -> float:
        return max(1.0, (until - time.monotonic()) * 1000)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=DashboardsEnv.DASHBOARD_CHROMIUM_PATH, timeout=left(),
        )
        try:
            context = browser.new_context(
                viewport={"width": WIDTH, "height": 900}, device_scale_factor=2, color_scheme="light",
                reduced_motion="reduce", service_workers="block", accept_downloads=False, locale=locale,
            )
            context.add_cookies([{"name": LOCALE_COOKIE, "value": locale, "url": app_url}])
            context.route("**/*", answerer(employee, dashboard_id, app_url))
            page = context.new_page()
            page.goto(
                f"{app_url}/visualisation/print/{dashboard_id}" + (f"?{query}" if query else ""), timeout=left(),
            )
            if page.wait_for_function(_SETTLED, timeout=left()).json_value() != "ready":
                raise RenderFailed("the page couldn't be read")
            page.wait_for_timeout(1200)  # the charts' first drawing
            height = page.evaluate("() => Math.ceil(document.querySelector('[data-print]').getBoundingClientRect().height)")
            if height > MOST_HEIGHT:
                raise RenderFailed("too tall")
            page.set_viewport_size({"width": WIDTH, "height": max(height, 200)})
            page.wait_for_timeout(300)
            if format_ == "pdf":
                page.emulate_media(media="screen")
                # the app's own margin is for printing on paper: it would cut the page in two
                page.add_style_tag(content="@page { margin: 0 !important; }")
                made = page.pdf(width=f"{WIDTH}px", height=f"{max(height, 200) + 1}px", print_background=True)
            else:
                made = page.screenshot(scale="device" if height <= SHARP_HEIGHT else "css", timeout=left())
        finally:
            browser.close()
    if len(made) > MOST_BYTES:
        raise RenderFailed("too large")
    return made
