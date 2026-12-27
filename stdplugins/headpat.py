# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from telethon import events, utils
from telethon.tl import types, functions
from uniborg import util

import re
import traceback
import asyncio
import random
import json
import urllib.request
import urllib.parse

pats = []
oops = (
    "OOPSIE WOOPSIE!! Uwu We madea fucky wucky!! A wittle fucko boingo! "
    "The code monkeys at our headquarters are working VEWY HAWD to fix "
    "this!"
)


@borg.on(events.NewMessage)
async def on_pat(event):
    if event.forward:
        return

    # user = borg.me.username
    m = re.match(rf"(?i)^\.headpat@?(.*)", event.raw_text)
    if not m or not await util.isAdmin(event):
        return

    global pats
    if not pats:
        try:
            pats = json.loads(
                urllib.request.urlopen(
                    urllib.request.Request(
                        "http://headp.at/js/pats.json",
                        headers={
                            "User-Agent": "Mozilla/5.0 (X11; U; Linux i686) "
                            "Gecko/20071127 Firefox/2.0.0.11"
                        },
                    )
                )
                .read()
                .decode("utf-8")
            )
        except Exception as e:
            print(e)
            print(traceback.format_exc())
            await event.reply(oops)
            return

    choice = urllib.parse.quote(random.choice(pats))
    borg.iter_participants(
        await event.input_chat, 9000
    )  # To have users' entities. Possibly redundant. TODO Only invoke once per chat per day?
    try:
        target = m.group(1)
        target_entity = None
        try:
            target_entity = await borg.get_entity(target)
        except:
            target_entity = borg.me
        await borg.send_message(
            await event.chat,
            f"[Pat!](https://headp.at/pats/{choice})[\u2063](tg://user?id={target_entity.id})",
        )
    except Exception as e:
        print(e)
        print(traceback.format_exc())
        await event.reply(oops)
        return
