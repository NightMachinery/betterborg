"""Opening an address a user chose: public hosts only, at every redirect."""

import asyncio
import logging
from pathlib import Path
import socket
import ssl
from unittest.mock import patch

import httpx
import pytest

from uniborg import common_util, public_http

PUBLIC, OTHER_PUBLIC = "93.184.216.34", "2606:4700::1111"
HOSTS = {
    "audio.example": [PUBLIC],
    "both.example": [OTHER_PUBLIC, PUBLIC],
    "mixed.example": [PUBLIC, "127.0.0.1"],
    "local.example": ["10.0.0.1"],
}


async def _getaddrinfo(host, port, **kwargs):
    if host not in HOSTS:
        try:
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            socket.inet_pton(family, host)
        except OSError:
            raise socket.gaierror("unknown") from None
        return [(0, 0, 0, "", (host, port))]
    return [(0, 0, 0, "", (address, port)) for address in HOSTS[host]]


def fetch(url, answer, **kwargs):
    """The status, final URL and body for URL; ANSWER plays every server."""

    async def main():
        asyncio.get_running_loop().getaddrinfo = _getaddrinfo
        transport = httpx.MockTransport(answer)
        async with public_http.stream(url, transport=transport, **kwargs) as found:
            body = await found.response.aread()
            return found.response.status_code, str(found.url), body

    return asyncio.run(main())


@pytest.mark.parametrize(
    "address",
    [
        *("127.0.0.1", "10.1.2.3", "192.168.1.1", "169.254.169.254", "0.0.0.0"),
        *("100.64.0.1", "100.100.1.1", "224.0.0.1", "255.255.255.255"),
        *("::1", "::", "fe80::1", "fd00::1", "ff02::1"),
        *("::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::1"),
    ],
)
def test_these_addresses_are_not_public(address):
    assert not public_http.public_address_p(address)


@pytest.mark.parametrize("address", [PUBLIC, OTHER_PUBLIC, "1.1.1.1"])
def test_these_addresses_are_public(address):
    assert public_http.public_address_p(address)


def test_the_connection_goes_to_the_checked_address():
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(200, content=b"sound")

    result = fetch("https://audio.example/a.mp3?x=1", answer)
    assert result == (200, "https://audio.example/a.mp3?x=1", b"sound")
    (request,) = requests
    assert request.url.host == PUBLIC
    assert request.headers["host"] == "audio.example"
    assert request.extensions["sni_hostname"] == "audio.example"


def test_the_next_address_is_tried_when_one_does_not_connect():
    tried = []

    def answer(request):
        tried.append(request.url.host)
        if request.url.host == PUBLIC:
            raise httpx.ConnectError("unreachable")
        return httpx.Response(200)

    assert fetch("http://both.example/", answer)[0] == 200
    assert tried == [PUBLIC, OTHER_PUBLIC]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/a.mp3",
        "http://[::1]/a.mp3",
        "http://local.example/a.mp3",
        "http://mixed.example/a.mp3",
        "http://unknown.example/a.mp3",
        "http://audio.example:6379/",
        "file:///etc/passwd",
        "http:///a.mp3",
    ],
)
def test_other_urls_are_refused_at_once_and_after_a_redirect(url):
    asked = []

    def redirect(request):
        asked.append(request.url.path)
        return httpx.Response(302, headers={"location": url})

    with pytest.raises(public_http.RefusedUrl):
        fetch(url, redirect)
    assert asked == []
    if not url.startswith("http:///"):
        with pytest.raises(public_http.RefusedUrl):
            fetch("http://audio.example/start", redirect)
        assert asked == ["/start"]


def test_redirects_are_followed_and_limited():
    def answer(request):
        assert "cookie" not in request.headers
        step = int(request.url.path.strip("/"))
        if step == 3:
            return httpx.Response(200, content=b"end")
        headers = {"location": f"/{step + 1}", "set-cookie": "a=b"}
        return httpx.Response(302, headers=headers)

    assert fetch("http://audio.example/0", answer)[1:] == (
        "http://audio.example/3",
        b"end",
    )
    with pytest.raises(public_http.RefusedUrl):
        fetch("http://audio.example/0", answer, max_redirects=2)


def test_the_media_type_comes_from_the_headers():
    def answer(request):
        assert request.headers["range"] == "bytes=0-0"
        return httpx.Response(206, headers={"content-type": "Audio/MPEG; x=y"})

    def fetch_type(url):
        async def main():
            asyncio.get_running_loop().getaddrinfo = _getaddrinfo
            return await common_util._check_url_mimetype(
                url,
                fetch=lambda *args, **kwargs: public_http.stream(
                    *args, transport=httpx.MockTransport(answer), **kwargs
                ),
            )

        return asyncio.run(main())

    assert fetch_type("http://audio.example/a") == "audio/mpeg"
    assert fetch_type("http://local.example/a") is None


class TestDownload:
    """`_download_audio_from_url` of the chat bot."""

    def download(self, tmp_path, *, url="http://audio.example/a", **kwargs):
        from test_llm_chat_failure_paths import plugin

        response = httpx.Response(**{"status_code": 200, **kwargs})

        async def main():
            asyncio.get_running_loop().getaddrinfo = _getaddrinfo
            return await plugin._download_audio_from_url(
                url,
                temp_dir=tmp_path,
                max_bytes=10,
                fetch=lambda url: public_http.stream(
                    url, transport=httpx.MockTransport(lambda request: response)
                ),
            )

        with patch.object(plugin, "logger", logging.getLogger("test"), create=True):
            return asyncio.run(main())

    def test_audio_is_saved(self, tmp_path):
        path, error = self.download(
            tmp_path, headers={"content-type": "audio/mpeg"}, content=b"sound"
        )
        assert error is None
        assert Path(path).read_bytes() == b"sound" and path.suffix == ".mp3"

    def test_an_audio_file_without_a_type_is_saved(self, tmp_path):
        headers = {"content-type": "application/octet-stream"}
        kwargs = dict(headers=headers, content=b"sound")
        url = "http://audio.example/a.m4a"
        assert self.download(tmp_path, url=url, **kwargs)[0].suffix == ".m4a"
        assert self.download(tmp_path, **kwargs)[0] is None

    def test_a_page_is_not_audio_whatever_its_name(self, tmp_path):
        path, error = self.download(
            tmp_path,
            url="http://audio.example/a.mp3",
            headers={"content-type": "application/json"},
            content=b"{}",
        )
        assert path is None and "audio" in error

    def test_the_size_is_limited_with_and_without_a_stated_length(self, tmp_path):
        async def chunks():
            for _ in range(5):
                yield b"1234"

        for content in (b"x" * 11, chunks()):
            path, error = self.download(
                tmp_path, headers={"content-type": "audio/mpeg"}, content=content
            )
            assert path is None and "larger than" in error

    def test_a_failure_names_no_address(self, tmp_path):
        path, error = self.download(tmp_path, url="http://local.example/a.mp3")
        assert path is None and "10.0.0.1" not in error
