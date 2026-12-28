"""Uploads to the Gemini Files API, against a fake of Google's client."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from google.genai import errors
import pytest

from uniborg import gemini_files


class _Files:
    """`client.aio.files`; STATES are what Google answers, one per question."""

    def __init__(self, *, states=("ACTIVE",), fail_upload=None, fail_delete=()):
        self.states, self.fail_upload = list(states), fail_upload
        self.fail_delete = list(fail_delete)
        self.stored, self.read = {}, []

    async def upload(self, *, file, config):
        if self.fail_upload is not None and len(self.stored) == self.fail_upload:
            raise OSError("no network")
        self.read.append(file.read())
        self.stored[config["name"]] = config["mime_type"]

    async def get(self, *, name):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return SimpleNamespace(uri=f"uri:{name}", state=SimpleNamespace(name=state))

    async def delete(self, *, name):
        if self.fail_delete:
            raise self.fail_delete.pop(0)
        if name not in self.stored:
            raise errors.ClientError(403, {"error": {"message": "no such file"}})
        del self.stored[name]


def _run(tmp_path, files, body=None, **options):
    local = []
    for name in ("a", "b"):
        (tmp_path / name).write_bytes(name.encode())
        local.append(gemini_files.LocalFile(str(tmp_path / name), "video/mp4"))
    client = SimpleNamespace(aio=SimpleNamespace(files=files, aclose=AsyncMock()))

    async def main():
        options.setdefault("sleep", AsyncMock())
        async with gemini_files.uploaded(local, client=client, **options) as uploads:
            assert set(files.stored) == {each.uri[len("uri:") :] for each in uploads}
            if body is not None:
                await body()
            return uploads

    try:
        return asyncio.run(main())
    finally:
        client.aio.aclose.assert_awaited_once()


def test_files_are_uploaded_and_then_deleted(tmp_path):
    files = _Files(states=("PROCESSING", "PROCESSING", "ACTIVE"))
    uploads = _run(tmp_path, files)
    assert [each.mime_type for each in uploads] == ["video/mp4"] * 2
    assert files.read == [b"a", b"b"]
    assert files.stored == {}


def test_a_failed_request_deletes_them_too(tmp_path):
    files = _Files()
    with pytest.raises(ZeroDivisionError):
        _run(tmp_path, files, body=AsyncMock(side_effect=ZeroDivisionError))
    assert files.stored == {}


@pytest.mark.parametrize(
    "options", [dict(fail_upload=1), dict(states=("FAILED",)), dict(states=("NEW",))]
)
def test_a_failed_upload_deletes_what_was_there(tmp_path, options):
    files = _Files(**options)
    with pytest.raises(gemini_files.UploadError):
        _run(tmp_path, files)
    assert files.stored == {}


def test_a_file_that_is_never_ready_is_given_up(tmp_path):
    files = _Files(states=("PROCESSING",))
    times = iter(range(0, 10**6, 400))
    with pytest.raises(gemini_files.UploadError, match="too long"):
        _run(tmp_path, files, clock=lambda: next(times))
    assert files.stored == {}


def test_a_cancelled_request_deletes_its_files(tmp_path):
    files = _Files()

    async def cancel():
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        _run(tmp_path, files, body=cancel)
    assert files.stored == {}


def _refused():
    return errors.ClientError(403, {"error": {"message": "refused"}})


def test_a_refused_deletion_is_logged_only_for_a_file_that_was_uploaded(
    tmp_path, caplog
):
    files = _Files(fail_delete=[_refused()])
    _run(tmp_path, files)
    (entry,) = caplog.records
    assert "refused to delete" in entry.getMessage()
    assert "files/" not in entry.getMessage()

    caplog.clear()
    with pytest.raises(gemini_files.UploadError):
        _run(tmp_path, _Files(fail_upload=1))
    assert not [each for each in caplog.records if "delete" in each.getMessage()]


def test_types_get_the_names_google_uses():
    assert gemini_files.file_type("video/x-m4v") in gemini_files.VIDEO_TYPES
    assert gemini_files.file_type("video/x-matroska") not in gemini_files.VIDEO_TYPES
