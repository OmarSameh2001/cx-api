from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from common.middleware.custom_domain_cors import CustomDomainCorsMiddleware
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

import models  # noqa: F401  -- register all SQLAlchemy mappers
from common.errors import http_exception_handler, validation_exception_handler
from common.middleware import (
    AuthenticationMiddleware,
    BodySizeLimitMiddleware,
    CookieOriginMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
import re
from loguru import logger
from common.services import captcha
from common.services.text_scoring import embeddings
from config import AuthEnv, SSOEnv
from db import engine
from modules.assignments.route import router as assignments_router
from modules.audit.route import router as audit_router
from modules.auth.route import router as auth_router
from modules.calendars.route import router as calendars_router
from modules.customer_assignments.route import router as customer_assignments_router
from modules.customers.route import router as customers_router
from modules.employees.route import router as employees_router
from modules.files.route import router as files_router
from modules.imports.route import router as imports_router
from modules.forms.route import router as forms_router
from modules.jobs.route import platform_router as worker_health_router, router as jobs_router
from modules.notifications.route import router as notifications_router
from modules.organisations.route import router as organisations_router
from modules.subscriptions.route import router as subscriptions_router
from modules.retention.route import router as retention_router
from modules.slack.route import router as slack_router
from modules.teams.route import router as teams_router
from modules.public_api.route import router as public_router
from modules.results.route import router as results_router
from modules.roles.route import router as roles_router
from modules.schemas.route import router as schemas_router
from modules.shared.lookup.route import router as lookups_router
from modules.submissions.route import router as submissions_router
from modules.units.route import router as units_router
from modules.lookup_lists.route import router as lookup_lists_router
from modules.custom_domains.route import router as custom_domains_router
from modules.connectors.route import router as connectors_router
from modules.workflow_instances.route import router as workflow_instances_router
from modules.workflow_tasks.route import router as workflow_tasks_router
from modules.delegations.route import router as delegations_router
from modules.workflows.route import router as workflows_router
from modules.data_tables.route import router as data_tables_router
from modules.system.route import router as system_router
from modules.dashboards.route import router as dashboards_router
from modules.datasets.route import router as datasets_router
from modules.kiosks.route import public_router as kiosk_public_router, router as kiosks_router
from modules.ai.route import router as ai_router
from modules.sso.route import PUBLIC_PATTERNS as SSO_PUBLIC_PATTERNS, router as sso_router
from modules.passwords.route import PUBLIC_PATTERNS as PASSWORD_PUBLIC_PATTERNS, router as passwords_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    if AuthEnv.IS_PRODUCTION and not captcha.is_enabled():
        # forms that ask for a CAPTCHA go without one when no provider is set up
        logger.warning(
            "CAPTCHA is off in production (CAPTCHA_PROVIDER, CAPTCHA_SITE_KEY, CAPTCHA_SECRET_KEY): "
            "public forms set to require it are not protected"
        )
    embeddings.preload()
    yield


# the interactive docs and the schema list every route: dev only
_docs = {} if not AuthEnv.IS_PRODUCTION else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="cx-api", lifespan=lifespan, **_docs)
# every error in the caller's language, with a stable code (common/i18n)
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)

APP_ORIGINS = ["http://localhost:3000", "https://cx-front-azure.vercel.app"]
# cookie sessions: a state-changing request must come from the app's own origin
# (inside CORS, so its refusal still carries CORS headers)
app.add_middleware(
    CookieOriginMiddleware,
    app_origins=[*APP_ORIGINS, SSOEnv.SSO_APP_URL],
    skip_patterns=[re.compile(p) for p in SSO_PUBLIC_PATTERNS],
)
app.add_middleware(
    AuthenticationMiddleware,
    public_prefixes=["/public/", "/internal/"],
    public_patterns=[*SSO_PUBLIC_PATTERNS, *PASSWORD_PUBLIC_PATTERNS],
)
# answers are small; cap what respondents can send (inside CORS so a 413 still
# carries CORS headers the browser can read)
app.add_middleware(
    BodySizeLimitMiddleware,
    max_bytes=256 * 1024,
    path_prefixes=["/public/", "/submissions", "/workflow-tasks"],
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=APP_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "Content-Language", "Content-Disposition", "X-Truncated"],
)
# respondent pages on an organisation's own domain (T2.10.17): public paths,
# no cookies
app.add_middleware(CustomDomainCorsMiddleware, app_origins=APP_ORIGINS)
# outermost: every request, refused ones included, gets a correlation ID
app.add_middleware(RequestContextMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

app.include_router(auth_router)
app.include_router(sso_router)
app.include_router(passwords_router)
app.include_router(imports_router)
app.include_router(employees_router)
app.include_router(forms_router)
app.include_router(submissions_router)
app.include_router(results_router)
app.include_router(assignments_router)
app.include_router(roles_router)
app.include_router(organisations_router)
app.include_router(subscriptions_router)
app.include_router(units_router)
app.include_router(lookup_lists_router)
app.include_router(custom_domains_router)
app.include_router(kiosks_router)
app.include_router(connectors_router)
app.include_router(workflows_router)
app.include_router(workflow_instances_router)
app.include_router(workflow_tasks_router)
app.include_router(delegations_router)
app.include_router(data_tables_router)
app.include_router(dashboards_router)
app.include_router(datasets_router)
app.include_router(kiosk_public_router)
app.include_router(customers_router)
app.include_router(retention_router)
app.include_router(slack_router)
app.include_router(teams_router)
app.include_router(calendars_router)
app.include_router(customer_assignments_router)
app.include_router(lookups_router)
app.include_router(public_router)
app.include_router(ai_router)
app.include_router(jobs_router)
app.include_router(worker_health_router)
app.include_router(system_router)
app.include_router(files_router)
app.include_router(audit_router)
app.include_router(notifications_router)
app.include_router(schemas_router)

# Parked (Mentions was dropped; E0.3): the tenants, keywords, mentions,
# platform-config and mention notification routers stay unmounted. Their
# modules and tables are kept.


@app.get("/")
def health():
    return {"status": "ok"}
