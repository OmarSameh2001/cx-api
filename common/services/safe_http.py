"""Calling a URL an organisation's admin typed in, without letting it reach
our own network (SSRF) (T2.10.20).

    from common.services import safe_http
    safe_http.check_url("https://acme.odoo.com")      # raises UnsafeUrl
    safe_http.post_json("https://acme.odoo.com/jsonrpc", {...}, timeout=15)

Rules: https only, no user name in the URL, and every address the host resolves
to must be a public one (not private, loopback, link-local, multicast or
reserved). The check is repeated when the connection is made, on the very
address then connected to, so a host that answers differently the second time
(DNS rebinding) is refused too. Redirects are never followed and the reply is
size-limited. CONNECTORS_ALLOW_PRIVATE_URLS=true turns the address and https
rules off, for tests against a stand-in on this machine only.
"""

import ipaddress
import json
import socket
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3 import PoolManager
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.util import connection as urllib3_connection

from config import ConnectorsEnv as Env

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class UnsafeUrl(Exception):
    """The URL isn't allowed. `code` is a short machine-readable reason.
    `retryable` is true only when the name couldn't be looked up, which may
    pass: a host that doesn't exist can't be told from a network that is down."""

    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class HttpFailure(Exception):
    """The call failed or the reply wasn't usable. `retryable` says whether
    trying again later may work (a timeout, a 5xx) or not (a 4xx, a redirect)."""

    def __init__(self, code: str, *, retryable: bool, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.status = status


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None:
        ip = ip.sixtofour
    return ip.is_global and not ip.is_multicast


def resolve(host: str, port: int) -> list[str]:
    """The addresses `host` points at, each checked. Raises UnsafeUrl when
    the name doesn't resolve or any address is not a public one."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError:  # not a host name at all
        raise UnsafeUrl("unresolvable")
    except socket.gaierror:
        raise UnsafeUrl("unresolvable", retryable=True)
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise UnsafeUrl("unresolvable")
    if not Env.CONNECTORS_ALLOW_PRIVATE_URLS and not all(_is_public(a) for a in addresses):
        raise UnsafeUrl("private_address")
    return addresses


def check_url(url: str) -> tuple[str, int]:
    """Validates the URL and returns (host, port). Resolves the name."""
    try:
        parts = urlsplit(url.strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        raise UnsafeUrl("invalid_url")
    allowed = ("https", "http") if Env.CONNECTORS_ALLOW_PRIVATE_URLS else ("https",)
    if not host:
        raise UnsafeUrl("invalid_url")
    if parts.scheme not in allowed:
        raise UnsafeUrl("https_only" if parts.scheme in ("http", "https") else "invalid_url")
    if parts.username or parts.password:
        raise UnsafeUrl("credentials_in_url")
    resolve(host, port or (443 if parts.scheme == "https" else 80))
    return host, port or (443 if parts.scheme == "https" else 80)


# --- connecting only to the address that was checked ----------------------------------


def _connect(self):
    # Same as urllib3's HTTPConnection._new_conn, but the address connected
    # to is the one just checked. TLS still verifies the host name.
    last: OSError | None = None
    for address in resolve(self._dns_host, self.port):  # every one checked; the first that answers wins
        try:
            return urllib3_connection.create_connection(
                (address, self.port), self.timeout, source_address=self.source_address,
                socket_options=self.socket_options,
            )
        except OSError as exc:
            last = exc
    raise last or OSError("no address")


class _Connection(HTTPConnection):
    _new_conn = _connect


class _SecureConnection(HTTPSConnection):
    _new_conn = _connect


class _Pool(HTTPConnectionPool):
    ConnectionCls = _Connection


class _SecurePool(HTTPSConnectionPool):
    ConnectionCls = _SecureConnection


class _Adapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self.poolmanager = PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _Pool, "https": _SecurePool}


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # no proxy from the environment: it would bypass the address check
    adapter = _Adapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def post_json(url: str, payload: Any, *, timeout: float | None = None, text_reply: bool = False) -> Any:
    """POSTs JSON and returns the decoded JSON reply (or, with text_reply,
    the reply as text: Slack webhooks answer "ok"). Raises UnsafeUrl or
    HttpFailure."""
    check_url(url)
    timeout = timeout or Env.CONNECTORS_TIMEOUT_SECONDS
    session = _session()
    try:
        with session.post(url, json=payload, timeout=timeout, allow_redirects=False, stream=True) as response:
            if 300 <= response.status_code < 400:
                raise HttpFailure("redirect", retryable=False, status=response.status_code)
            if response.status_code >= 500 or response.status_code == 429:
                raise HttpFailure("server_error", retryable=True, status=response.status_code)
            if response.status_code >= 400:
                raise HttpFailure("rejected", retryable=False, status=response.status_code)
            body = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise HttpFailure("too_large", retryable=False, status=response.status_code)
            try:
                if text_reply:
                    return bytes(body).decode("utf-8", errors="replace")
                return json.loads(bytes(body).decode("utf-8"))
            except (ValueError, UnicodeError):
                raise HttpFailure("not_json", retryable=False, status=response.status_code)
    except requests.Timeout:
        raise HttpFailure("timeout", retryable=True)
    except requests.exceptions.SSLError:
        raise HttpFailure("tls_error", retryable=False)
    except requests.RequestException:
        raise HttpFailure("unreachable", retryable=True)
    finally:
        session.close()
