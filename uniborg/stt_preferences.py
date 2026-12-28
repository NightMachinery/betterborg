"""Each user's settings of the Transcribe bot: provider, model and GPT backend.

They are in the database of the API keys, which the chat bot and Transcribe
share, because a bot admin can see and change them in the chat bot
(`/codexUsers`). Older releases kept one file per user under
`~/.borg/stt_preferences/`; `import_files` copies those once.
"""

import json
import logging
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy import Column, Integer, String
from sqlalchemy.exc import SQLAlchemyError

from uniborg import llm_db, openai_providers, stt_providers

logger = logging.getLogger(__name__)

SAVE_FAILED = "Your settings could not be saved. Please try again."


class PreferencesError(Exception):
    """Settings that could not be saved; the message is for the user."""


class SttPreferencesRecord(llm_db.Base):
    __tablename__ = "stt_preferences"
    user_id = Column(Integer, primary_key=True, autoincrement=False)
    #: JSON object.
    data = Column(String, nullable=False)


llm_db.Base.metadata.create_all(llm_db.engine)


def _parsed(text: Optional[str]) -> dict:
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class DatabaseStore:
    """One JSON object per user."""

    def __init__(self, *, session_factory=None):
        self._session_factory = session_factory or llm_db.Session

    def get(self, user_id: int) -> dict:
        with self._session_factory() as session:
            row = session.get(SttPreferencesRecord, user_id)
            return _parsed(row.data if row is not None else None)

    def update(self, user_id: int, change: Callable[[dict], None]) -> None:
        """Applies CHANGE to USER_ID's settings, in one transaction.

        Two processes write them, so the lock comes before the read.
        """
        try:
            with self._session_factory() as session:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                row = session.get(SttPreferencesRecord, user_id)
                data = _parsed(row.data if row is not None else None)
                change(data)
                session.merge(
                    SttPreferencesRecord(user_id=user_id, data=json.dumps(data))
                )
                session.commit()
        except SQLAlchemyError as exc:
            logger.error("STT settings were not saved: %s", type(exc).__name__)
            raise PreferencesError(SAVE_FAILED) from exc

    def add_missing(self, user_id: int, data: dict) -> bool:
        """Saves DATA unless USER_ID has settings; returns whether it did."""
        with self._session_factory() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if session.get(SttPreferencesRecord, user_id) is not None:
                return False
            session.add(SttPreferencesRecord(user_id=user_id, data=json.dumps(data)))
            session.commit()
            return True


class SttPreferences:
    """The settings by name. A choice no longer offered counts as the default."""

    def __init__(self, *, store=None):
        self.store = store or DatabaseStore()

    def data(self, user_id: int) -> dict:
        return self.store.get(user_id)

    def set(self, user_id: int, **values) -> None:
        self.store.update(user_id, lambda data: data.update(values))

    def provider(self, user_id: int) -> str:
        return stt_providers.normalize_provider(self.data(user_id).get("provider"))

    def set_provider(self, user_id: int, provider: str) -> None:
        if provider not in stt_providers.PROVIDERS:
            raise ValueError("Unknown STT provider")
        self.set(user_id, provider=provider)

    def model(self, user_id: int) -> str:
        """USER_ID's model on their provider: an id, or `stt_models.AUTO`."""
        data = self.data(user_id)
        provider = stt_providers.normalize_provider(data.get("provider"))
        choice = (data.get("provider_models") or {}).get(provider)
        if choice is None and provider == stt_providers.GEMINI:
            choice = data.get("model")
        return stt_providers.normalize_model(provider, choice)

    def set_model(self, user_id: int, choice: str) -> None:
        """Saves CHOICE for the provider USER_ID uses now."""

        def change(data: dict) -> None:
            provider = stt_providers.normalize_provider(data.get("provider"))
            model = stt_providers.normalize_model(provider, choice)
            data["provider_models"] = {
                **(data.get("provider_models") or {}),
                provider: model,
            }
            if provider == stt_providers.GEMINI:
                data["model"] = model

        self.store.update(user_id, change)

    def openai_backend_chosen(self, user_id: int) -> bool:
        choice = self.data(user_id).get("openai_provider")
        return choice in stt_providers.OPENAI_BACKEND_CHOICES

    def openai_backend(self, user_id: int) -> str:
        """Where USER_ID's GPT transcriptions run, chat's default when unset."""
        choice = self.data(user_id).get("openai_provider")
        return (
            choice
            if choice in stt_providers.OPENAI_BACKEND_CHOICES
            else openai_providers.DEFAULT
        )

    def set_openai_backend(self, user_id: int, backend: str) -> None:
        if backend not in stt_providers.OPENAI_BACKEND_CHOICES:
            raise ValueError("Unknown OpenAI backend")
        self.set(user_id, openai_provider=backend)


def import_files(*, folder: Optional[Path] = None, store=None) -> int:
    """Copies the settings files in FOLDER for users without settings here.

    The files stay. Returns how many were copied.
    """
    folder = Path.home() / ".borg/stt_preferences" if folder is None else Path(folder)
    store = store or DatabaseStore()
    copied = 0
    for path in folder.glob("*.json"):
        if not path.stem.isdigit():
            continue
        try:
            data = _parsed(path.read_text(encoding="utf-8"))
            copied += bool(data) and store.add_missing(int(path.stem), data)
        except (OSError, ValueError, SQLAlchemyError) as exc:
            logger.error("STT settings file not imported: %s", type(exc).__name__)
    return copied
