"""Limits on what one request, or one user, may cost a bot that anyone can use."""

import asyncio
from collections import Counter
import contextlib
import re
import shutil
from typing import Dict, Iterable, Optional

MB = 1000 * 1000

#: Most filesystems allow 255 bytes for a name; downloads get a prefix too.
FILE_NAME_MAX_BYTES = 200


class MediaRefused(Exception):
    """Files that a request cannot use; the text is for the user."""


class MediaTooLarge(MediaRefused):
    """The files of a request exceed its limit; the text is for the user."""

    def __init__(self, *, size: int, limit: int):
        self.size, self.limit = size, limit
        super().__init__(
            f"These files are too large ({-(-size // MB)} MB). "
            f"I can take {limit // MB} MB per request, including the message "
            "you reply to and its album."
        )


def media_size(messages: Iterable) -> int:
    """The bytes a download of MESSAGES would take, as Telegram states them."""
    files = (getattr(message, "file", None) for message in messages)
    return sum(getattr(file, "size", None) or 0 for file in files)


def check_media_size(messages: Iterable, max_bytes: Optional[int]) -> None:
    """Raises MediaTooLarge when MESSAGES hold more than MAX_BYTES (None: any)."""
    if max_bytes is None:
        return
    size = media_size(messages)
    if size > max_bytes:
        raise MediaTooLarge(size=size, limit=max_bytes)


class NoDiskSpace(MediaRefused):
    def __init__(self, *, size: int):
        super().__init__(
            f"My server has too little free disk space for these files ({-(-size // MB)}"
            " MB) right now. Try again later, or send smaller files."
        )


class DiskBudget:
    """Keeps RESERVE bytes of the disk free of downloads.

    Requests that run at the same time count with their full size, as they may
    not have written it yet. Files of up to SMALL bytes are always taken.
    """

    def __init__(
        self,
        *,
        reserve: int = 5000 * MB,
        small: int = 20 * MB,
        disk_usage=shutil.disk_usage,
    ):
        self.reserve, self.small = reserve, small
        self._disk_usage = disk_usage
        self._held = 0

    @contextlib.contextmanager
    def held(self, size: int, *, folder):
        """Holds SIZE bytes in FOLDER, or raises NoDiskSpace."""
        if size > self.small:
            free = self._disk_usage(folder).free - self._held - self.reserve
            if size > free:
                raise NoDiskSpace(size=size)
        self._held += size
        try:
            yield
        finally:
            self._held -= size


def safe_file_name(name: str, *, max_bytes: int = FILE_NAME_MAX_BYTES) -> str:
    """NAME, which its sender chose, without control characters and cut to MAX_BYTES.

    The extension stays, as programs go by it.
    """
    name = "".join(c if c.isprintable() else "_" for c in name)
    if len(name.encode("utf-8", "replace")) <= max_bytes:
        return name
    match = re.search(r"\.\w{1,10}$", name)
    extension = match.group() if match else ""
    stem = name[: len(name) - len(extension)].encode("utf-8", "replace")
    room = max_bytes - len(extension.encode())
    return stem[:room].decode("utf-8", "ignore") + extension


class UserSlots:
    """At most LIMIT requests of each user at a time."""

    def __init__(self, limit: int):
        self.limit = limit
        self._running: Counter = Counter()
        self._waiting: Dict[int, asyncio.Semaphore] = {}

    def running(self, user_id: int) -> int:
        return self._running[user_id]

    def enter(self, user_id: int) -> bool:
        """Takes a slot, or returns False when none is free. Pair with `leave`."""
        if self._running[user_id] >= self.limit:
            return False
        self._running[user_id] += 1
        return True

    def leave(self, user_id: int) -> None:
        self._running[user_id] -= 1
        if self._running[user_id] <= 0:
            del self._running[user_id]

    @contextlib.contextmanager
    def held(self, user_id: int, *, limited: bool = True):
        """Yields whether a slot is free, and holds it. Always so if not LIMITED."""
        taken = limited and self.enter(user_id)
        try:
            yield taken or not limited
        finally:
            if taken:
                self.leave(user_id)

    @contextlib.asynccontextmanager
    async def wait(self, user_id: int):
        """Holds a slot, after waiting for one in order."""
        semaphore = self._waiting.setdefault(user_id, asyncio.Semaphore(self.limit))
        self._running[user_id] += 1
        try:
            async with semaphore:
                yield
        finally:
            self.leave(user_id)
            if user_id not in self._running:
                self._waiting.pop(user_id, None)


class MediaBudget:
    """The bytes one request may download, given out message by message."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self._taken: set = set()

    def take(self, message) -> bool:
        """Whether MESSAGE's file fits; it is then counted, once."""
        key = (getattr(message, "chat_id", None), message.id)
        return self.take_size(media_size([message]), key=key)

    def take_size(self, size: int, *, key) -> bool:
        """Whether SIZE more bytes fit; they are then counted, once per KEY."""
        if key in self._taken:
            return True
        if self.used + size > self.limit:
            return False
        self.used += size
        self._taken.add(key)
        return True
