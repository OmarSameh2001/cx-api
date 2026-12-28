"""Security headers on every response, and the cross-site check for cookies."""

from typing import Iterable, Optional
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from common import i18n
from config import AuthEnv

UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


class SecurityHeadersMiddleware:
    """nosniff, no framing, a short Referrer-Policy, no copy kept by the browser
    or a proxy and, when cookies are Secure (production), HSTS. A header a
    route set itself is kept."""

    def __init__(self, app: ASGIApp):
        self.app = app
        self.headers = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"cache-control", b"no-store"),
        ]
        if AuthEnv.COOKIE_SECURE:
            self.headers.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                headers.extend(h for h in self.headers if h[0] not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _origin_of(value: str) -> Optional[str]:
    parts = urlsplit(value)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


class CookieOriginMiddleware:
    """CSRF guard for cookie sessions. With SameSite=none the browser sends the
    login cookies on requests made by any site, so a state-changing request
    that rides on a cookie (no Authorization header) must say it comes from
    the app: its Origin (or Referer) has to be one of the app's origins.
    Requests with no Origin and no Referer are not browsers' cross-site
    requests (curl, servers) and pass. Public respondent paths, internal
    calls and the SSO browser redirects don't use the cookies and are skipped.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        app_origins: Iterable[str],
        skip_prefixes: Iterable[str] = ("/public/", "/internal/"),
        skip_patterns: Iterable = (),
    ):
        self.app = app
        self.origins = {o for o in (_origin_of(x) for x in app_origins) if o}
        self.skip_prefixes = tuple(skip_prefixes)
        self.skip_patterns = tuple(skip_patterns)

    def _refused(self, request: Request) -> bool:
        if request.method not in UNSAFE_METHODS:
            return False
        path = request.scope["path"]  # not request.url's, which the Host header has a say in
        if path.startswith(self.skip_prefixes) or any(p.fullmatch(path) for p in self.skip_patterns):
            return False
        if request.headers.get("authorization"):
            return False  # a header isn't sent by the browser on its own
        if AuthEnv.ACCESS_COOKIE_NAME not in request.cookies and AuthEnv.REFRESH_COOKIE_NAME not in request.cookies:
            return False
        origin = request.headers.get("origin")
        if origin is None:
            referer = request.headers.get("referer")
            if referer is None:
                return False
            return _origin_of(referer) not in self.origins
        return origin.lower() not in self.origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            if self._refused(request):
                locale = i18n.request_locale(request)
                response = JSONResponse(
                    status_code=403,
                    content={
                        "error": "cross_site_refused",
                        "detail": i18n.t("auth.cross_site_refused", locale),
                    },
                    headers={"Content-Language": locale},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
