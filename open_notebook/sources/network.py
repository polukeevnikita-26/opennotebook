import ipaddress
import re
import socket
from dataclasses import dataclass
from time import monotonic
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from urllib3 import HTTPConnectionPool, HTTPSConnectionPool, Timeout
from urllib3.exceptions import HTTPError

from open_notebook.sources.base import SourceError

_PORTS = {"http": 80, "https": 443}
_REDIRECT = {301, 302, 303, 307, 308}
_NAT64 = tuple(ipaddress.ip_network(block) for block in ("64:ff9b::/96", "64:ff9b:1::/48"))
_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def is_public_address(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and (
        address.ipv4_mapped or address.sixtofour or address.teredo or any(address in block for block in _NAT64)
    ):
        return False
    return address.is_global and not (address.is_multicast or address.is_reserved or address.is_loopback)


def canonical_url(value: str) -> str:
    value = value.strip()
    if len(value) > 4000 or "\\" in value or any(char.isspace() or ord(char) < 32 for char in value):
        raise SourceError("invalid_url", "Malformed HTTP(S) URL.")
    try:
        parts = urlsplit(value)
        hostname = (parts.hostname or "").rstrip(".")
        port = parts.port
        if parts.scheme not in _PORTS or not hostname or parts.username is not None or parts.password is not None:
            raise ValueError
        if port is not None and port != _PORTS[parts.scheme]:
            raise ValueError
        if "%" in hostname:
            raise ValueError
        if ":" in hostname:
            host = f"[{ipaddress.IPv6Address(hostname)}]"
        else:
            host = hostname.encode("idna").decode("ascii").lower()
            if any(not _HOSTNAME.fullmatch(label) for label in host.split(".")):
                raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise SourceError("invalid_url", "Use an HTTP(S) URL with a valid host and standard web port.") from exc

    if host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local", ".internal")):
        raise SourceError("unsafe_url", "Local and private network destinations are blocked.")
    try:
        address = str(ipaddress.ip_address(host.strip("[]")))
    except ValueError:
        pass
    else:
        if not is_public_address(address):
            raise SourceError("unsafe_url", "Local and private network destinations are blocked.")
    return urlunsplit((
        parts.scheme,
        host,
        quote(parts.path or "/", safe="/%!$&'()*+,-.:;=@_~"),
        quote(parts.query, safe="!$&'()*+,-./:;=?@%_~"),
        "",
    ))


def resolve_public(host: str, port: int) -> list[str]:
    try:
        socket_results = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SourceError("network_error", "Could not resolve the public web host.") from exc
    addresses = list(dict.fromkeys(item[4][0] for item in socket_results))
    if not addresses or any(not is_public_address(address) for address in addresses):
        raise SourceError("unsafe_url", "DNS returned a local, private, or reserved address.")
    return addresses


@dataclass(frozen=True)
class WebResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes


class PublicWebFetcher:
    """Resolve and vet each hop, then connect to the validated IP with original TLS SNI."""

    def fetch(
        self, url: str, *, max_bytes: int = 5 * 1024**2, seconds: float = 15,
        same_origin: tuple[str, str] | None = None,
    ) -> WebResponse:
        deadline = monotonic() + seconds
        for hop in range(6):
            url = canonical_url(url)
            parts = urlsplit(url)
            if same_origin and (parts.scheme, parts.netloc) != same_origin:
                raise SourceError("browser_resource_blocked", "The browser cannot fetch cross-origin resources.")
            response = self._request(url, max_bytes, deadline)
            if response.status not in _REDIRECT:
                return response
            target = response.headers.get("location")
            if not target or hop == 5:
                break
            url = urljoin(url, target)
        raise SourceError("redirect_error", "The public page returned an invalid redirect chain.")

    def _request(self, url: str, max_bytes: int, deadline: float) -> WebResponse:
        parts = urlsplit(url)
        host = parts.hostname
        port = _PORTS[parts.scheme]
        target = urlunsplit(("", "", parts.path, parts.query, ""))
        for address in resolve_public(host, port):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            timeout = Timeout(connect=min(3, remaining), read=min(5, remaining), total=remaining)
            if parts.scheme == "https":
                pool = HTTPSConnectionPool(address, port, timeout=timeout, server_hostname=host, assert_hostname=host)
            else:
                pool = HTTPConnectionPool(address, port, timeout=timeout)
            response = None
            try:
                response = pool.urlopen(
                    "GET", target, headers={"Host": parts.netloc, "User-Agent": "OpenNotebook/0.2",
                                             "Accept-Encoding": "identity"},
                    retries=False, redirect=False, preload_content=False,
                )
                headers = {key.lower(): value for key, value in response.headers.items()}
                data = bytearray()
                if 200 <= response.status < 300:
                    for chunk in response.stream(65536, decode_content=True):
                        if monotonic() > deadline:
                            raise SourceError("network_timeout", "The web request exceeded its time limit.")
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise SourceError("response_too_large", "The public web page exceeds the download limit.")
                return WebResponse(url, response.status, headers, bytes(data))
            except (OSError, HTTPError):
                continue
            finally:
                if response is not None:
                    response.close()
                pool.close()
        raise SourceError("network_error", "Could not connect to the validated public web host.")
