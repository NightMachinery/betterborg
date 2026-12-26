"""What a language lesson brought up, noted in a file that a vocabulary game reads.

One line of JSON per answer that has something to note
(docs/llm_chat_prompting.md, "Lesson notes"). Off unless the server's config
names the one account whose lessons are noted: `wanted_p`.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
from typing import Awaitable, Callable, List, Literal, Optional

from pydantic import BaseModel, Field

from uniborg import llm_chat_config, prompts

logger = logging.getLogger(__name__)

WORDS_MAX = 8
MISTAKES_MAX = 5
WORD_CHARS_MAX = 60
GLOSS_CHARS_MAX = 80
TEXT_CHARS_MAX = 120

Category = Literal[
    "gender",
    "case",
    "verb form",
    "word order",
    "separable verb",
    "tense",
    "auxiliary verb",
    "adjective ending",
    "preposition",
    "pronoun",
    "plural",
    "negation",
    "word choice",
    "spelling",
]


class Word(BaseModel):
    kind: Literal["vocab", "phrase"]
    text: str
    gloss: str
    asked: Optional[Literal["meaning", "word"]] = None


class Mistake(BaseModel):
    category: Category
    said: str
    corrected: str
    why: str
    item: Optional[str] = None


class Notes(BaseModel):
    words: List[Word] = Field(default_factory=list)
    mistakes: List[Mistake] = Field(default_factory=list)


def wanted_p(
    user_id: Optional[int],
    *,
    config: Optional[llm_chat_config.LLMChatConfig] = None,
) -> bool:
    """Whether USER_ID's lessons are noted: only the account the config names."""
    config = config or llm_chat_config.load_config()
    return user_id is not None and user_id == config.lesson_notes_user


def directory() -> Path:
    return Path.home() / ".borg" / "lesson-notes"


def path(language_code: str, *, folder: Optional[Path] = None) -> Path:
    if not re.fullmatch(r"[a-z]{2,8}", language_code):
        raise ValueError(f"Not a language code: {language_code!r}")
    return (folder or directory()) / f"{language_code}.jsonl"


def _clean(text: Optional[str]) -> str:
    """TEXT on one line, without the Markdown a model may copy from the answer."""
    return " ".join(re.sub(r"[*_`]+", "", text or "").split())


def _clip(text: Optional[str], limit: int) -> str:
    return _clean(text)[:limit].rstrip()


def _bare(text: str) -> str:
    """TEXT without what is never a mistake: capitals and punctuation."""
    return " ".join(re.sub(r"[^\w\s]", " ", text).casefold().split())


def _slip_p(said: str, corrected: str) -> bool:
    """Whether a spelling differs only by umlauts or swapped letters.

    Keyboards and fast fingers do that. "ei" for "ie" is a real mistake.
    """

    def plain(text):
        text = _bare(text).replace("ß", "ss")
        for umlaut, letter in ("äa", "öo", "üu"):
            text = text.replace(umlaut, letter).replace(f"{letter}e", letter)
        return text

    said, corrected = plain(said), plain(corrected)
    if said == corrected:
        return True
    return sorted(said) == sorted(corrected) and (
        said.replace("ie", "ei") != corrected.replace("ie", "ei")
    )


def record(notes: Notes, *, note_id: str) -> Optional[dict]:
    """The line for NOTES within the limits, or None when nothing is left."""
    words, seen = [], set()
    for word in notes.words:
        text, gloss = _clean(word.text), _clip(word.gloss, GLOSS_CHARS_MAX)
        #: Half a word is worse than none.
        if not text or not gloss or len(text) > WORD_CHARS_MAX or _bare(text) in seen:
            continue
        seen.add(_bare(text))
        words.append(dict(kind=word.kind, text=text, gloss=gloss))
        if word.asked:
            words[-1]["asked"] = word.asked

    #: A word they did not know and wrote in another language is asked for,
    #: and must not count as a mistake as well.
    asked_for = {_bare(word["text"]) for word in words if word.get("asked") == "word"}
    mistakes = []
    for mistake in notes.mistakes:
        said = _clip(mistake.said, TEXT_CHARS_MAX)
        corrected = _clip(mistake.corrected, TEXT_CHARS_MAX)
        if not said or not corrected or _bare(said) == _bare(corrected):
            continue
        if mistake.category == "spelling" and _slip_p(said, corrected):
            continue
        item = _clean(mistake.item)
        if mistake.category == "word choice" and item and _bare(item) in asked_for:
            continue
        mistakes.append(
            dict(
                category=mistake.category,
                said=said,
                corrected=corrected,
                why=_clip(mistake.why, TEXT_CHARS_MAX),
            )
        )
        if item and len(item) <= WORD_CHARS_MAX:
            mistakes[-1]["item"] = item

    if not (words or mistakes):
        return None
    return dict(id=note_id, words=words[:WORDS_MAX], mistakes=mistakes[:MISTAKES_MAX])


def append(line: dict, *, language_code: str, folder: Optional[Path] = None) -> None:
    """Add LINE to the language's file in one write; only this user may read it."""
    target = path(language_code, folder=folder)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target.parent.chmod(0o700)
    data = (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def prompt(*, language: str, message: str, answer: str) -> str:
    text = prompts.read("magic/lesson-notes").replace("{language}", language)
    #: Both at once, so that a message holding "{answer}" stays as it is.
    parts = {"{message}": message, "{answer}": answer}
    return re.sub(r"\{message\}|\{answer\}", lambda match: parts[match.group()], text)


async def note(
    *,
    note_id: str,
    language: str,
    language_code: str,
    message: str,
    answer: str,
    generate: Callable[[str], Awaitable[Notes]],
    folder: Optional[Path] = None,
) -> Optional[dict]:
    """Note what MESSAGE and its ANSWER brought up; the line, if there was one.

    Runs in the background after the answer, so a failure is only logged. The
    log gets no text of the lesson.
    """
    try:
        notes = await generate(
            prompt(language=language, message=message, answer=answer)
        )
        line = record(notes, note_id=note_id)
        if line is not None:
            append(line, language_code=language_code, folder=folder)
        return line
    except Exception as e:
        logger.warning("Could not note a lesson: %s", type(e).__name__)
        return None
