"""What a language lesson brought up, noted in a file that a vocabulary game reads.

One line of JSON per answer that has something to note
(docs/llm_chat_prompting.md, "Lesson notes"). Off unless the server's config
names the one account whose lessons are noted. Asking a model for the notes and
writing them both take a `Writer`, and `writer_for` gives one for that account only.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from typing import Awaitable, Callable, List, Literal, Optional
import unicodedata

from pydantic import BaseModel, Field

from uniborg import llm_chat_config, prompts

logger = logging.getLogger(__name__)

WORDS_MAX = 8
MISTAKES_MAX = 5
#: The game cuts every field here.
FIELD_CHARS_MAX = 60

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
    #: What to practise: a word, or a point of grammar by its general name.
    item: str
    kind: Literal["vocab", "phrase", "grammar"]
    gloss: str


class Notes(BaseModel):
    words: List[Word] = Field(default_factory=list)
    mistakes: List[Mistake] = Field(default_factory=list)


@dataclass(frozen=True)
class Question:
    """What an answer was given to, as far as the learner made it themselves."""

    #: Their own words, never those of a message they only ask about.
    text: str = ""
    #: They spoke: their words are only in the answer, which begins with them.
    spoken_p: bool = False
    #: It came with a file or picture of theirs.
    file_p: bool = False
    #: They ask about a message that is not known to be theirs.
    others_p: bool = False

    def described(self) -> str:
        """The learner's side for the note request."""
        parts = [self.text] if self.text else []
        if self.spoken_p:
            parts.append(
                "(A voice message: the answer begins with what the teacher heard.)"
            )
        if self.file_p:
            parts.append("(With a file or picture, which only the teacher saw.)")
        if self.others_p:
            parts.append(
                "(About a message that SOMEBODY ELSE wrote, which is left out here. "
                "Its mistakes are not the learner's.)"
            )
        return "\n".join(parts) or "(Nothing: the learner lets the teacher begin.)"

    def wrote_p(self, said: str) -> bool:
        """Whether SAID can be the learner's: its words are in their own text.

        Their speech is not in any text, so it passes, but not when the answer
        is also about somebody else's message.
        """
        if self.spoken_p and not self.others_p:
            return True
        words = set(_plain(_clean(said)).split())
        return bool(words) and words <= set(_plain(_clean(self.text)).split())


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
    text = unicodedata.normalize("NFC", text)
    return " ".join(re.sub(r"[^\w\s]", " ", text).casefold().split())


def _plain(text: str) -> str:
    """`_bare` TEXT with its umlauts as the letters a keyboard without them has."""
    text = _bare(text).replace("ß", "ss")
    for umlaut, letter in ("äa", "öo", "üu"):
        text = text.replace(umlaut, letter).replace(f"{letter}e", letter)
    return text


def _slip_p(said: str, corrected: str) -> bool:
    """Whether a spelling differs only by umlauts or swapped letters.

    Keyboards and fast fingers do that. "ei" for "ie" is a real mistake.
    """
    said, corrected = _plain(said), _plain(corrected)
    if said == corrected:
        return True
    return sorted(said) == sorted(corrected) and (
        said.replace("ie", "ei") != corrected.replace("ie", "ei")
    )


def record(notes: Notes, *, note_id: str, question: Question) -> Optional[dict]:
    """The line for NOTES within the limits, or None when nothing is left.

    A mistake counts only if the learner made it (`Question.wrote_p`) and it
    names what to practise.
    """
    words, seen = [], set()
    for word in notes.words:
        text, gloss = _clean(word.text), _clip(word.gloss, FIELD_CHARS_MAX)
        #: Half a word is worse than none.
        if not text or not gloss or len(text) > FIELD_CHARS_MAX or _bare(text) in seen:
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
        said = _clip(mistake.said, FIELD_CHARS_MAX)
        corrected = _clip(mistake.corrected, FIELD_CHARS_MAX)
        if not said or not corrected or _bare(said) == _bare(corrected):
            continue
        if not question.wrote_p(mistake.said):
            continue
        if mistake.category == "spelling" and _slip_p(said, corrected):
            continue
        item, gloss = _clean(mistake.item), _clip(mistake.gloss, FIELD_CHARS_MAX)
        if not item or not gloss or len(item) > FIELD_CHARS_MAX:
            continue
        if mistake.category == "word choice" and _bare(item) in asked_for:
            continue
        mistakes.append(
            dict(
                category=mistake.category,
                said=said,
                corrected=corrected,
                item=item,
                kind=mistake.kind,
                gloss=gloss,
            )
        )

    if not (words or mistakes):
        return None
    return dict(id=note_id, words=words[:WORDS_MAX], mistakes=mistakes[:MISTAKES_MAX])


def prompt(*, language: str, question: Question, answer: str) -> str:
    text = prompts.read("magic/lesson-notes").replace("{language}", language)
    #: Both at once, so that a message holding "{answer}" stays as it is.
    parts = {"{message}": question.described(), "{answer}": answer}
    return re.sub(r"\{message\}|\{answer\}", lambda match: parts[match.group()], text)


class Writer:
    """Notes the lessons of the one account that the config names.

    It cannot be made for any other account. `writer_for` is how to get one.
    """

    def __init__(
        self,
        user_id: Optional[int],
        *,
        config: Optional[llm_chat_config.LLMChatConfig] = None,
        folder: Optional[Path] = None,
    ):
        config = config or llm_chat_config.load_config()
        if user_id is None or user_id != config.lesson_notes_user:
            raise PermissionError("Lessons are noted only for the configured account")
        self._folder = folder

    def _append(self, line: dict, *, language_code: str) -> None:
        """Add LINE to the language's file in one write; only this user may read it."""
        target = path(language_code, folder=self._folder)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.parent.chmod(0o700)
        data = (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    async def note(
        self,
        *,
        note_id: str,
        language: str,
        language_code: str,
        question: Question,
        answer: str,
        generate: Callable[[str], Awaitable[Notes]],
    ) -> Optional[dict]:
        """Note what QUESTION and its ANSWER brought up; the line, if there was one.

        Runs in the background after the answer, so a failure is only logged. The
        log gets no text of the lesson.
        """
        try:
            notes = await generate(
                prompt(language=language, question=question, answer=answer)
            )
            line = record(notes, note_id=note_id, question=question)
            if line is not None:
                self._append(line, language_code=language_code)
            return line
        except Exception as e:
            logger.warning("Could not note a lesson: %s", type(e).__name__)
            return None


def writer_for(
    user_id: Optional[int],
    *,
    config: Optional[llm_chat_config.LLMChatConfig] = None,
    folder: Optional[Path] = None,
) -> Optional[Writer]:
    """The writer of USER_ID's lesson notes; None for everybody but the
    account the config names."""
    try:
        return Writer(user_id, config=config, folder=folder)
    except PermissionError:
        return None
