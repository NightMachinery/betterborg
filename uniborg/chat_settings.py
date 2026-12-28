"""The chats that features of the shell bot work in, from a file outside the repository.

`borg_chats_file` names the file (default: `~/.config/borg/chats`). It has one feature
per line with its chat ids, and `#` starts a comment:

    timetracker: -1000000000001
    books: -1000000000002, -1000000000003

There is no default chat: a feature that the file does not name is off.
"""

import logging
import os
from pathlib import Path
import re
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = "~/.config/borg/chats"

#: The features reported as off, as a plugin that is reloaded asks again.
_reported = set()


def _path() -> Path:
    return Path(os.environ.get("borg_chats_file") or DEFAULT_PATH).expanduser()


def parse(text: str, *, where: str = "chats") -> dict:
    """The chat ids of each feature in TEXT.

    Anything else raises ValueError, which names the line but not what it says.
    """
    chats = {}
    for number, line in enumerate(text.splitlines(), start=1):
        entry = line.partition("#")[0].strip()
        if not entry:
            continue
        match = re.fullmatch(r"(\w+)\s*:\s*(-?[0-9]+(?:\s*,\s*-?[0-9]+)*)", entry)
        if match is None:
            raise ValueError(f"{where}, line {number}: not `feature: chat id, ...`")
        feature, ids = match.groups()
        if feature in chats:
            raise ValueError(f"{where}, line {number}: {feature} is there twice")
        chats[feature] = tuple(int(chat_id) for chat_id in ids.split(","))
    return chats


def chat_ids(feature: str) -> tuple:
    """The chats FEATURE works in. Without any, the log says once that it is off."""
    path = _path()
    try:
        ids = parse(path.read_text(), where=str(path)).get(feature, ())
    except FileNotFoundError:
        ids = ()
    if not ids and feature not in _reported:
        _reported.add(feature)
        logger.warning("%s is off: %s names no chat for it", feature, path)
    return ids


def chat_id(feature: str) -> Optional[int]:
    """The one chat FEATURE works in, or None; several raise ValueError."""
    ids = chat_ids(feature)
    if len(ids) > 1:
        raise ValueError(f"{_path()}: {feature} takes one chat")
    return ids[0] if ids else None
