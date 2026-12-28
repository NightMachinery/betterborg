"""Files that Google AI Studio keeps for one request (the Gemini Files API).

It is for media too large to travel inside a request. Google takes 2 GB per file
and 20 GB per project, at no cost, and deletes a file after 48 hours:
https://ai.google.dev/gemini-api/docs/files. `uploaded` deletes its files itself
as soon as the request is over. The SDK reads a file in pieces of 8 MB, so its
size does not matter for memory. Vertex AI has no such API.
"""

import asyncio
import contextlib
from dataclasses import dataclass
import logging
from typing import Awaitable, Callable, Iterable
import uuid

logger = logging.getLogger(__name__)

FILE_MAX_BYTES = 2 * 1024**3
#: Google reads an uploaded video before a model can; a long one takes minutes.
READY_TIMEOUT = 15 * 60
POLL_INTERVAL = 3
DELETE_TIMEOUT = 10
DELETE_ATTEMPTS = 3

#: https://ai.google.dev/gemini-api/docs/video-understanding and `audio`.
VIDEO_TYPES = frozenset(
    f"video/{name}"
    for name in "mp4 mpeg quicktime mov avi x-flv mpg webm wmv 3gpp".split()
)
AUDIO_TYPES = frozenset(
    f"audio/{name}"
    for name in "wav mp3 aiff aac ogg flac mpeg m4a l16 opus alaw mulaw webm".split()
)
#: Other names of the types above.
TYPE_ALIASES = {
    "video/x-m4v": "video/mp4",
    "video/x-msvideo": "video/avi",
    "video/x-ms-wmv": "video/wmv",
    "audio/x-wav": "audio/wav",
    "audio/x-m4a": "audio/m4a",
    "audio/x-flac": "audio/flac",
}


def file_type(mime_type: str) -> str:
    """MIME_TYPE as Google names it."""
    return TYPE_ALIASES.get(mime_type, mime_type)


class UploadError(Exception):
    """The files could not be made available to the model."""


@dataclass(frozen=True)
class LocalFile:
    path: str
    mime_type: str


@dataclass(frozen=True)
class UploadedFile:
    uri: str
    mime_type: str


async def _until_ready(client, name: str, *, sleep, clock) -> object:
    deadline = clock() + READY_TIMEOUT
    while True:
        file = await client.aio.files.get(name=name)
        state = getattr(file.state, "name", file.state)
        if state == "ACTIVE":
            return file
        elif state in ("PROCESSING", "STATE_UNSPECIFIED", None):
            if clock() > deadline:
                raise UploadError("Google took too long to read the file")
            await sleep(POLL_INTERVAL)
        elif state == "FAILED":
            raise UploadError("Google could not read the file")
        else:
            raise UploadError(f"unknown file state {state!r}")


async def _delete(client, names: Iterable[str], *, finished, sleep) -> None:
    """Deletes the files NAMES; FINISHED holds those that Google has taken."""
    from google.genai import errors

    async def delete(name: str) -> None:
        for attempt in range(1, DELETE_ATTEMPTS + 1):
            try:
                await asyncio.wait_for(
                    client.aio.files.delete(name=name), DELETE_TIMEOUT
                )
                return
            except Exception as exc:
                if isinstance(exc, errors.ClientError) and exc.code in (403, 404):
                    #: Google answers 403 for a file that does not exist too.
                    if exc.code == 403 and name in finished:
                        logger.warning(
                            "Google refused to delete an uploaded file (403); if it"
                            " is still there, Google deletes it after 48 hours"
                        )
                    return
                if attempt == DELETE_ATTEMPTS:
                    logger.warning(
                        "An uploaded file was not deleted (%s); Google deletes it"
                        " after 48 hours",
                        type(exc).__name__,
                    )
                else:
                    await sleep(attempt)

    await asyncio.gather(*(delete(name) for name in names))
    with contextlib.suppress(Exception):
        await client.aio.aclose()


@contextlib.asynccontextmanager
async def uploaded(
    files: Iterable[LocalFile],
    *,
    client,
    sleep: Callable[[float], Awaitable] = asyncio.sleep,
    clock: Callable[[], float] = None,
):
    """Yields FILES as `UploadedFile`s, in order, and deletes them afterwards.

    CLIENT is a `genai.Client`, which is closed at the end. Entering raises
    `UploadError` when a file cannot be uploaded or read.
    """
    clock = clock or asyncio.get_running_loop().time
    names, finished = [], set()
    try:
        try:
            for file in files:
                #: A name chosen here can be deleted even if the upload is
                #: cancelled before Google's answer arrives.
                name = f"files/{uuid.uuid4().hex}"
                names.append(name)
                #: An open file, as the SDK sends the name of a path along.
                with open(file.path, "rb") as source:
                    await client.aio.files.upload(
                        file=source, config={"name": name, "mime_type": file.mime_type}
                    )
                finished.add(name)
            ready = [
                await _until_ready(client, name, sleep=sleep, clock=clock)
                for name in names
            ]
        except UploadError:
            raise
        except Exception as exc:
            logger.warning("Upload to the Files API failed: %s", type(exc).__name__)
            raise UploadError(type(exc).__name__) from exc
        yield [
            UploadedFile(uri=done.uri, mime_type=file.mime_type)
            for done, file in zip(ready, files, strict=True)
        ]
    finally:
        #: A cancelled request must not leave its files behind.
        await asyncio.shield(
            asyncio.ensure_future(
                _delete(client, names, finished=finished, sleep=asyncio.sleep)
            )
        )
