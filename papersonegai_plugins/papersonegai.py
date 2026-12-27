import asyncio

from pynight.common_ss import ss_get
from pynight.common_files import mkdir
import sqlite3
import os
from telethon import (
    TelegramClient,
    events,
    Button,
)
from uniborg import bot_util
from uniborg.request_limits import UserSlots
from sqlalchemy import create_engine, Column, Integer, String, and_
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

# Setting up SQLAlchemy
Base = declarative_base()


class UserFormat(Base):
    __tablename__ = "user_formats"
    user_id = Column(Integer, primary_key=True)
    format = Column(String, nullable=False)


# Create an SQLite database engine and session
db_path = os.path.expanduser("~/.borg/papersonegai/main.db")
mkdir(db_path, do_dirname=True)
engine = create_engine(f"sqlite:///{db_path}", echo=False)
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine)
session = Session()


def get_user_format(user_id):
    result = session.query(UserFormat).filter_by(user_id=user_id).first()
    return result.format if result else None


def set_user_format(user_id, format):
    user_format = session.query(UserFormat).filter_by(user_id=user_id).first()
    if user_format:
        user_format.format = format
    else:
        user_format = UserFormat(user_id=user_id, format=format)
        session.add(user_format)
    session.commit()


# Ensure to close the session and connection when the script or application ends
import atexit


def close_session():
    session.close()


atexit.register(close_session)


@borg.on(bot_util.UserMessage(pattern=r"/format"))
async def format_command_handler(event):
    keyboard = [
        [Button.inline("JSON", "json_format"), Button.inline("CSV", "csv_format")],
    ]
    await borg.send_message(
        event.sender_id, "Please select a format:", buttons=keyboard
    )


@borg.on(events.CallbackQuery(pattern="json_format"))
async def json_format_handler(event):
    set_user_format(event.sender_id, "json")
    await event.answer("You selected JSON format!")


@borg.on(events.CallbackQuery(pattern="csv_format"))
async def csv_format_handler(event):
    set_user_format(event.sender_id, "csv")
    await event.answer("You selected CSV format!")


MAX_LINES = 20
LOOKUP_TIMEOUT = 60  # seconds
#: One message of a user after the other.
SLOTS = UserSlots(1)


async def _look_up(request, **options):
    """The results of `ss_get`, which blocks, for one line of a message."""
    return await asyncio.wait_for(
        asyncio.to_thread(ss_get, urls=[request], **options), LOOKUP_TIMEOUT
    )


@borg.on(bot_util.UserMessage(pattern=r"(?im)^(?!/)((?:.|\n)+)$"))
async def papers_handler(event):
    if (
        event.message.forward != None
        or event.reply_to_msg_id != None
        or not event.sender
    ):
        return

    lines = [line for line in event.pattern_match.group(1).split("\n") if line.strip()]
    async with SLOTS.wait(event.sender_id):
        await _answer_lines(event, lines[:MAX_LINES])
        if len(lines) > MAX_LINES:
            await event.reply(
                f"I look up at most {MAX_LINES} lines per message. "
                "Please send the other lines again."
            )


async def _answer_lines(event, lines):
    for req in lines:
        first_name = event.sender.first_name
        sender_id = event.sender_id
        print(
            f"User (id={sender_id}, username={event.sender.username}, name={first_name}) requested {req}"
        )

        output_format = get_user_format(sender_id) or "csv"
        mode = "v1"
        adder = first_name or ""
        json_indent = 2
        parallel = True
        flat_p = mode != "all"

        try:
            results = await _look_up(
                req,
                adder=adder,
                flat_p=flat_p,
                mode=mode,
                output_format=output_format,
                json_indent=json_indent,
                parallel=parallel,
            )
        except asyncio.TimeoutError:
            await event.reply("Semantic Scholar did not answer in time.")
            continue

        for res in results:
            if res.success:
                await event.reply(f"```\n{res.value}\n```", parse_mode="markdown")
            else:
                await event.reply(
                    f"Error:\n```\n{res.error_message}\n```", parse_mode="markdown"
                )
