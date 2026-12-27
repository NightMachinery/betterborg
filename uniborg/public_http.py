"""HTTP GET of an address that a user chose, on the public internet only.

Every hop of a redirect is checked: all the addresses of its host must be public,
and the connection goes to an address that was checked, so a name that resolves
differently a moment later changes nothing.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import ipaddress
import socket
from typing import List, Mapping, Optional

import httpx

MAX_REDIRECTS = 10
REDIRECTS = {301, 302, 303, 307, 308}
#: Ports of mail, database and remote login servers.
REFUSED_PORTS = {22, 23, 25, 53, 110, 143, 465, 587, 993, 995, 1433, 3306, 5432, 6379}
#: IPv6 addresses that stand for an IPv4 address, which may be a private one.
TRANSLATED_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("64:ff9b::/96", "2002::/16", "2001::/32")
)


class RefusedUrl(Exception):
    """The URL is not for us to open; the text names no address."""


@dataclass(frozen=True)
class PublicResponse:
    """A response whose body is still to be read, and the URL that gave it."""

    response: httpx.Response
    url: httpx.URL

    @property
    def content_type(self) -> str:
        header = self.response.headers.get("content-type", "")
        return header.partition(";")[0].strip().lower()


def public_address_p(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 6 and any(ip in network for network in TRANSLATED_NETWORKS):
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


async def public_addresses(host: str, port: int) -> List[str]:
    """The addresses of HOST, IPv4 first; raises RefusedUrl unless all are public."""
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise RefusedUrl("The host of this URL was not found.") from None
    addresses = list(dict.fromkeys(entry[4][0] for entry in found))
    try:
        public = bool(addresses) and all(map(public_address_p, addresses))
    except ValueError:
        public = False
    if not public:
        raise RefusedUrl("This URL does not lead to a public address.")
    return sorted(addresses, key=lambda address: ":" in address)


async def _checked_addresses(url: httpx.URL) -> List[str]:
    if url.scheme not in ("http", "https") or not url.host:
        raise RefusedUrl("Only http and https URLs work.")
    port = url.port or {"http": 80, "https": 443}[url.scheme]
    if port in REFUSED_PORTS:
        raise RefusedUrl("This port is not allowed.")
    #: `raw_host` is the ASCII form of an international name.
    return await public_addresses(url.raw_host.decode("ascii").strip("[]"), port)


async def _send(
    client: httpx.AsyncClient, url: httpx.URL, headers: Mapping[str, str]
) -> httpx.Response:
    """GETs URL from the first of its checked addresses that takes the connection."""
    error: Optional[Exception] = None
    for address in await _checked_addresses(url):
        request = client.build_request(
            "GET",
            url.copy_with(host=address),
            headers={**headers, "Host": url.netloc.decode("ascii")},
            #: The certificate is checked against this name too.
            extensions={"sni_hostname": url.raw_host.decode("ascii")},
        )
        try:
            return await client.send(request, stream=True, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            error = e
    raise error


@asynccontextmanager
async def stream(
    url: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 60,
    max_redirects: int = MAX_REDIRECTS,
    transport: Optional[httpx.AsyncBaseTransport] = None,
):
    """Yields the PublicResponse of URL, after its redirects.

    Raises RefusedUrl, or httpx's own errors.
    """
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        raise RefusedUrl("This URL is not valid.") from None
    async with httpx.AsyncClient(
        timeout=timeout, trust_env=False, transport=transport
    ) as client:
        for _ in range(max_redirects + 1):
            response = await _send(client, target, headers or {})
            try:
                location = response.headers.get("location")
                if response.status_code not in REDIRECTS or not location:
                    yield PublicResponse(response, target)
                    return
            finally:
                await response.aclose()
            #: A cookie would go to the next host, as both may share an address.
            client.cookies.clear()
            try:
                target = target.join(location)
            except httpx.InvalidURL:
                raise RefusedUrl("This URL redirects to an invalid one.") from None
        raise RefusedUrl("This URL redirects too often.")
