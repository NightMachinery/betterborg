"""Where the bots keep what they write.

- **Run folder**: one bot's session file, `data/` and `dls/`. The environment
  variable `borg_run_dir` names it; without it they stay in the working folder.
- **State files**: what bots share, or keep between runs, under `~/.borg`. Each
  has a folder of its own, so that a host can give a bot some of them and not
  the others, together with the files SQLite puts next to a database.

It imports only the standard library.
"""

import os
from pathlib import Path
from typing import Mapping, Optional

RUN_DIR_ENV = "borg_run_dir"


def run_dir(*, environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """The run folder as an absolute path, or None when none is set."""
    environ = os.environ if environ is None else environ
    value = environ.get(RUN_DIR_ENV)
    return Path(value).expanduser().absolute() if value else None


def session_path(session, *, environ: Optional[Mapping[str, str]] = None):
    """What Telethon opens for SESSION: its path in the run folder, if there is one.

    A session object is returned as it is.
    """
    folder = run_dir(environ=environ)
    if folder is None or not isinstance(session, str):
        return session
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(folder / session)


def state_file(folder: str, name: str, *, root: Optional[Path] = None) -> Path:
    """`~/.borg/FOLDER/NAME`, or `~/.borg/NAME` while only that older file exists."""
    root = Path.home() / ".borg" if root is None else Path(root)
    path, older = root / folder / name, root / name
    return older if older.exists() and not path.exists() else path
