"""`..ptv WORDS`: videos in the saved file lists whose path has all the WORDS (admins)."""

from telethon import events
from uniborg import util


@borg.on(events.NewMessage(pattern=r"(?i)^\.{2}ptv (.*)$"))
async def ptv_handler(event):
    if not (await util.isAdmin(event) and event.message.forward is None):
        return
    #: An argument array: each word is quoted, so the message is never code.
    command = ["ptv", event.pattern_match.group(1)]
    await util.aget_brishz(event, command, album_mode=False)
