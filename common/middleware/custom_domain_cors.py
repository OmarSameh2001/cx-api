from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PUBLIC_PREFIX = "/public/"
METHODS = "GET, POST, PUT, DELETE, OPTIONS"


def _verified_owner(origin: str):
    from db import system_session
    from modules.custom_domains import service

    # reads every organisation's domains: whose this one is isn't known yet
    with system_session() as db:
        return service.organisation_for_origin(db, origin)


class CustomDomainCorsMiddleware:
    """Lets the respondent pages on an organisation's own verified domain
    (T2.10.17) call the public API: /public/ paths only, and never with
    cookies, so a domain whose DNS later points somewhere else can't act for
    anybody signed in to the app. The app's own origins are CORSMiddleware's.
    Goes outside it."""

    def __init__(self, app: ASGIApp, *, app_origins: list[str]):
        self.app = app
        self.app_origins = set(app_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(PUBLIC_PREFIX):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"origin")
        origin = raw.decode("latin-1") if raw else None
        if not origin or origin in self.app_origins or await run_in_threadpool(_verified_owner, origin) is None:
            await self.app(scope, receive, send)
            return

        allow = [
            (b"access-control-allow-origin", origin.encode("latin-1")),
            (b"vary", b"Origin"),
        ]
        if scope["method"] == "OPTIONS" and b"access-control-request-method" in headers:
            asked = headers.get(b"access-control-request-headers", b"")
            await send({"type": "http.response.start", "status": 200, "headers": [
                *allow,
                (b"access-control-allow-methods", METHODS.encode()),
                (b"access-control-allow-headers", asked[:1000]),
                (b"access-control-max-age", b"600"),
                (b"content-length", b"0"),
            ]})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_allowed(message: Message) -> None:
            if message["type"] == "http.response.start":
                kept = [h for h in message.get("headers", []) if not h[0].lower().startswith(b"access-control-")]
                message["headers"] = [
                    *kept, *allow, (b"access-control-expose-headers", b"X-Request-ID, Content-Language"),
                ]
            await send(message)

        await self.app(scope, receive, send_allowed)
