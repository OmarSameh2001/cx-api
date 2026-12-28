"""M3 check, A6: a call to an address an admin typed in ends in time and stays
small whatever the server does, and the path a rule looks at is the one that is
routed, never one made with the Host header.

The servers here are real sockets on this machine."""

import base64
import gzip
import json
import socket
import threading
import time
from datetime import date

import jwt
import pytest
from starlette.requests import Request

from common.middleware import AuthenticationMiddleware, CookieOriginMiddleware
from common.services import safe_http
from common.services.safe_http import HttpFailure, post_json
from config import AuthEnv, ConnectorsEnv, SSOEnv
from modules.auth import service as auth_service
from modules.sso import service as sso_service
from tests.conftest import employee_token


@pytest.fixture
def server(monkeypatch):
    """`server(talk)` answers each call with talk(connection); its URL comes back.
    `server.asked` holds what was sent to it."""
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", True)
    stop, listeners, threads = threading.Event(), [], []

    def serve(talk):
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)

        def one(connection):
            with connection:
                asked = b""
                while b"\r\n\r\n{" not in asked:  # the headers and the start of the JSON sent
                    asked += connection.recv(65536) or b"\r\n\r\n{"
                serve.asked.append(asked)
                try:
                    talk(connection, stop)
                except OSError:
                    pass  # the caller hung up

        def accept():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                threads.append(threading.Thread(target=one, args=(connection,), daemon=True))
                threads[-1].start()

        threading.Thread(target=accept, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}/jsonrpc"

    serve.asked = []
    yield serve
    stop.set()
    for listener in listeners:
        listener.close()
    for thread in threads:
        thread.join(5)


def reply(body: bytes, *headers: str, status="200 OK"):
    head = "\r\n".join([f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", "Connection: close", *headers])
    return lambda connection, stop: connection.sendall(head.encode() + b"\r\n\r\n" + body)


def drip(start: bytes, piece: bytes):
    """Something every 50 ms, for ever: no single read ever times out."""
    def talk(connection, stop):
        connection.sendall(start)
        while not stop.wait(0.05):
            connection.sendall(piece)

    return talk


def failure(url, *, timeout) -> tuple[HttpFailure, float]:
    began = time.monotonic()
    with pytest.raises(HttpFailure) as exc:
        post_json(url, {}, timeout=timeout)
    return exc.value, time.monotonic() - began


def test_an_ordinary_answer_is_read_and_asked_for_unpacked(server):
    url = server(reply(json.dumps({"result": "نعم"}).encode()))
    assert post_json(url, {"a": 1}, timeout=5) == {"result": "نعم"}
    assert b"accept-encoding: identity\r\n" in server.asked[0].lower()
    assert post_json(server(reply(b"ok")), {}, timeout=5, text_reply=True) == "ok"


def test_several_pieces_and_no_length_are_an_ordinary_answer(server):
    chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n{\"a\"\r\n3\r\n: 1\r\n1\r\n}\r\n0\r\n\r\n"
    assert post_json(server(lambda c, stop: c.sendall(chunked)), {}, timeout=5) == {"a": 1}
    until_closed = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{}"
    assert post_json(server(lambda c, stop: c.sendall(until_closed)), {}, timeout=5) == {}


@pytest.mark.parametrize("start, piece", [
    (b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n", b" "),
    (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n", b" "),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"1\r\n \r\n"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"1"),  # the size of a piece itself
    (b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"),  # still in the headers
    (b"HTTP/1.1 ", b"2"),
    (b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/\r\n", b"X"),
])
def test_an_answer_that_trickles_in_is_cut_off(server, start, piece):
    found, took = failure(server(drip(start, piece)), timeout=0.6)
    assert (found.code, found.retryable) == ("timeout", True)
    assert took < 3


def test_a_server_that_says_nothing_is_a_timeout(server):
    found, took = failure(server(lambda c, stop: stop.wait(10)), timeout=0.4)
    assert found.code == "timeout" and took < 3


def test_an_endless_answer_is_too_large(server, monkeypatch):
    monkeypatch.setattr(safe_http, "MAX_RESPONSE_BYTES", 100_000)

    def talk(connection, stop):
        connection.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
        while not stop.is_set():
            connection.sendall(b" " * 65536)

    found, _ = failure(server(talk), timeout=10)
    assert (found.code, found.retryable) == ("too_large", False)


def test_the_body_of_a_redirect_is_never_read(server):
    """requests would read all of it before it says that it's a redirect."""
    sent = []

    def talk(connection, stop):
        connection.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/\r\nConnection: close\r\n\r\n")
        while not stop.is_set():
            connection.sendall(b" " * 65536)
            sent.append(65536)

    found, took = failure(server(talk), timeout=5)
    assert (found.code, found.retryable, found.status) == ("redirect", False, 302)
    assert took < 4 and sum(sent) < 50_000_000


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_a_packed_answer_is_not_unpacked(server, encoding):
    """A few KB can hold gigabytes, and one of urllib3's unpackers never ended."""
    bomb = gzip.compress(b" " * 5_000_000)
    found, _ = failure(server(reply(bomb, f"Content-Encoding: {encoding}")), timeout=5)
    assert (found.code, found.retryable) == ("not_json", False)


def test_an_answer_too_deep_to_read_is_not_json(server):
    found, _ = failure(server(reply(b"[" * 200_000)), timeout=5)
    assert found.code == "not_json"


def test_a_host_with_many_addresses_gets_no_more_time(monkeypatch):
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", True)
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"127.0.0.{n}", port)) for n in range(1, 100)])
    given = []

    def slow(address, timeout, **kw):
        given.append(timeout)
        time.sleep(0.1)
        raise TimeoutError

    monkeypatch.setattr(safe_http.urllib3_connection, "create_connection", slow)
    found, took = failure("https://acme.example.com", timeout=0.35)
    assert found.code == "timeout" and took < 2
    assert len(given) <= 4 and max(given) <= 0.35 and given == sorted(given, reverse=True)


def test_nothing_is_left_running_after_a_call(server):
    before = {t.ident for t in threading.enumerate() if isinstance(t, threading.Timer)}
    post_json(server(reply(b"{}")), {}, timeout=30)
    time.sleep(0.1)
    assert {t.ident for t in threading.enumerate() if isinstance(t, threading.Timer)} <= before
    assert safe_http._limit.get() is None


# --- the path that rules look at ------------------------------------------------------------

# each turns request.url's path into an open one, as Starlette built it before 1.0.1
HOSTS = ["x/auth/logout?", "x/public/?", "x/?", "x/auth/refresh#", "x/internal/?"]


def scope(path: str, host: str, method="POST", **headers) -> dict:
    return {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "scheme": "http", "server": ("testserver", 80),
        "headers": [(b"host", host.encode()), *((k.encode(), v.encode()) for k, v in headers.items())],
    }


class PoisonedUrl:
    path = "/auth/logout"


@pytest.fixture
def poisoned(monkeypatch):
    """Whatever the framework makes of a Host header next: request.url says an open path."""
    monkeypatch.setattr(Request, "url", property(lambda self: PoisonedUrl))


@pytest.mark.parametrize("host", HOSTS)
def test_a_forged_host_opens_no_path(client, host):
    assert client.get("/employees", headers={"Host": host}).status_code == 401


def test_the_sign_in_check_reads_the_routed_path(client, poisoned):
    assert client.get("/employees").json()["error"] == "token_missing"
    assert client.get("/").status_code == 200


def test_an_ended_subscription_stays_read_only(client, poisoned, monkeypatch):
    monkeypatch.setattr(auth_service, "verify_session", lambda db, payload: date(2020, 1, 1))
    res = client.post("/dashboards", headers=employee_token(permissions=["dashboards:update"]), json={"name": "x"})
    assert (res.status_code, res.json()["error"]) == (403, "organisations.subscription_expired")


def test_the_cross_site_check_reads_the_routed_path(poisoned):
    guard = CookieOriginMiddleware(None, app_origins=["https://app.test"], skip_patterns=())
    cookies = {"cookie": f"{AuthEnv.ACCESS_COOKIE_NAME}=t", "origin": "https://evil.test"}
    monkey = PoisonedUrl.path
    try:
        PoisonedUrl.path = "/public/x"
        assert guard._refused(Request(scope("/employees", "x", **cookies)))
        assert not guard._refused(Request(scope("/public/forms/t", "x", **cookies)))
    finally:
        PoisonedUrl.path = monkey


def test_an_open_path_is_matched_as_before():
    guard = AuthenticationMiddleware(None, public_prefixes=["/public/"])
    assert guard._is_public("/public/forms/t") and guard._is_public("/auth/logout")
    assert not guard._is_public("/employees") and not guard._is_public("/x/public/")

# --- tokens, as PyJWT reads them now ----------------------------------------------------------

NOW = int(time.time())
CLAIMS = {"iss": AuthEnv.JWT_ISSUER, "iat": NOW, "exp": NOW + 600, "typ": "access", "principal": "employee", "id": 1,
          "sub": "employee:1", "jti": "j", "organisation_id": 10, "is_admin": True, "is_platform_admin": True}


def part(value) -> str:
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def forged(secret: str, claims=CLAIMS) -> dict[str, str]:
    good = jwt.encode(claims, secret, algorithm="HS256")
    head, body, signature = good.split(".")
    deep = b"[" * 2500 + b"]" * 2500
    return {
        "another secret": jwt.encode(claims, "another-secret-that-is-long-enough-too", algorithm="HS256"),
        "another algorithm": jwt.encode(claims, secret, algorithm="HS512"),
        "no signature": f"{part({'alg': 'none', 'typ': 'JWT'})}.{body}.",
        "signature cut": good[:-5],
        "claims changed": f"{head}.{part({**claims, 'id': 2})}.{signature}",
        "not base64": f"{head}.{body}.!!!",
        "not a token": "x", "empty parts": "..",
        "deep header": f"{part(deep)}.{body}.{signature}",
        "deep claims": f"{head}.{part(deep)}.{signature}",
        "detached": f"{part({'alg': 'HS256', 'b64': False, 'crit': ['b64']})}..{signature}",
        "a key to fetch": f"{part({'alg': 'RS256', 'kid': 'x', 'jku': 'http://127.0.0.1/'})}.{body}.{signature}",
        "over": jwt.encode({**claims, "exp": NOW - 60}, secret, algorithm="HS256"),
        "an end that isn't a time": jwt.encode({**claims, "exp": [1]}, secret, algorithm="HS256"),
        "another issuer": jwt.encode({**claims, "iss": "x"}, secret, algorithm="HS256"),
        "no end": jwt.encode({k: v for k, v in claims.items() if k != "exp"}, secret, algorithm="HS256"),
    }


@pytest.mark.parametrize("kind", list(forged("a-secret-that-is-long-enough-to-sign")))
def test_a_forged_token_is_refused_everywhere(client, db, kind):
    """A 401 each time, never a 500: whatever PyJWT raises is caught."""
    res = client.get("/employees", headers={"Authorization": f"Bearer {forged(AuthEnv.JWT_SECRET)[kind]}"})
    assert res.status_code == 401 and res.json()["error"].startswith("token_")
    refresh = forged(AuthEnv.JWT_REFRESH_SECRET, {**CLAIMS, "typ": "refresh"})[kind]
    with pytest.raises(auth_service.AuthError) as exc:
        auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)
    assert exc.value.code == "auth.invalid_refresh_token"
    assert auth_service.logout(db, refresh_token=refresh) == 0
    assert sso_service._unsign(forged(SSOEnv.SSO_STATE_SECRET, {**CLAIMS, "typ": "sso_flow"})[kind], "sso_flow") is None
