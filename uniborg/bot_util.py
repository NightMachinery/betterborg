"""
Shared utilities for implementing bot features within the Uniborg framework.
This includes command registration, generic handlers, and message processing helpers.
"""

from pynight.common_icecream import ic
import asyncio
import hashlib
from telethon import events
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.types import BotCommand, BotCommandScopeDefault

from typing import Optional, Dict

from uniborg import llm_db
from uniborg import tg_compat
from uniborg import util
from uniborg.constants import BOT_META_INFO_PREFIX

# --- Shared State ---

# A set to track processed media group IDs to avoid redundant processing of albums.
PROCESSED_GROUP_IDS = set()


# --- Messages ---


class UserMessage(events.NewMessage):
    """`events.NewMessage`, without the messages that this bot itself sent.

    Telegram may hand a bot its own messages after a gap in the updates. They
    can hold any text that a user made the bot say, so they are no commands and
    no questions. A user account that runs a plugin does see its own.
    """

    def filter(self, event):
        me = getattr(event.client, "me", None)
        if getattr(me, "bot", False) and event.message.out:
            return None
        return super().filter(event)


# --- Bot Initialization ---


async def register_bot_commands(borg, commands: list[dict]):
    """
    Sets the bot's command menu in the Telegram UI.

    Args:
        borg: The Uniborg client instance.
        commands (list[dict]): A list of command dictionaries, each with
                               'command' and 'description' keys.
    """
    is_bot = await borg.is_bot()
    if not is_bot:
        print("Bot_Util: Skipping command registration for a userbot.")
        return

    print("Bot_Util: Setting bot commands...")
    try:
        # Wait a moment for the client to be fully ready
        await asyncio.sleep(5)
        entries = [BotCommand(c["command"], c["description"]) for c in commands]
        # Update the existing English menu as well as the fallback for every locale.
        for lang_code in ("", "en"):
            await borg(
                SetBotCommandsRequest(
                    scope=BotCommandScopeDefault(),
                    lang_code=lang_code,
                    commands=entries,
                )
            )
        print("Bot_Util: Bot command menu has been successfully updated.")
    except Exception as e:
        print(f"Bot_Util: Failed to set bot commands: {e}")


# --- Message Processing Utilities ---


async def expand_and_sort_messages_with_groups(event, initial_messages):
    """
    Expands a list of messages to include all members of any media groups
    represented in the initial list, returning a sorted, unique list.
    """
    final_messages_map = {m.id: m for m in initial_messages}
    processed_group_ids = set()
    messages_to_check = list(initial_messages)

    for msg in messages_to_check:
        group_id = msg.grouped_id
        if group_id and group_id not in processed_group_ids:
            try:
                # Fetch messages in the vicinity to find all group members
                k = 20  # Search range
                search_ids = range(msg.id - k, msg.id + k + 1)
                messages_in_vicinity = await event.client.get_messages(
                    event.chat_id, ids=list(search_ids)
                )
                for m in messages_in_vicinity:
                    if m and m.grouped_id == group_id:
                        final_messages_map[m.id] = m
                processed_group_ids.add(group_id)
            except Exception as e:
                print(f"Bot_Util: Could not expand message group {group_id}: {e}")

    return sorted(final_messages_map.values(), key=lambda m: m.id)


# --- Shared Model Key Sanitization ---

SANITIZATION_MAP = {
    ":": "__COLON__",
    "-": "__DASH__",
    ".": "__DOT__",
}

# Global mapping for hash-to-key resolution
_callback_hash_map: Dict[str, str] = {}

# Telegram callback_data limit (64 bytes) minus buffer for prefix space
MAX_CALLBACK_DATA_LENGTH = 40

# Hash prefix and length for callback keys
CALLBACK_HASH_PREFIX = "HASH_"
CALLBACK_HASH_LENGTH = 30


def generate_callback_hash(key: str) -> str:
    """Generate a short hash for long callback keys."""
    hash_obj = hashlib.sha256(key.encode("utf-8"))
    hash_str = f"{CALLBACK_HASH_PREFIX}{hash_obj.hexdigest()[:CALLBACK_HASH_LENGTH]}"
    _callback_hash_map[hash_str] = key
    return hash_str


def resolve_callback_hash(hash_key: str) -> str:
    """Resolve a hash back to the original key."""
    return _callback_hash_map.get(hash_key, hash_key)


def sanitize_callback_data(key: str) -> str:
    """Sanitize key for use in Telegram callback data, using hash for long keys."""
    # First try regular sanitization
    sanitized = key
    for char, replacement in SANITIZATION_MAP.items():
        sanitized = sanitized.replace(char, replacement)

    # If the result is too long, use hash instead
    if len(sanitized) > MAX_CALLBACK_DATA_LENGTH:
        return generate_callback_hash(key)

    return sanitized


def unsanitize_callback_data(sanitized_key: str) -> str:
    """Restore original key from sanitized callback data."""
    # Check if it's a hash first (by prefix)
    if (
        sanitized_key.startswith(CALLBACK_HASH_PREFIX)
        and sanitized_key in _callback_hash_map
    ):
        return _callback_hash_map[sanitized_key]

    # Otherwise, reverse normal sanitization
    for char, replacement in SANITIZATION_MAP.items():
        sanitized_key = sanitized_key.replace(replacement, char)
    return sanitized_key


def populate_callback_hash_map(*model_choices_dicts):
    """Populate the callback hash map with all known model choices at startup."""
    for model_choices in model_choices_dicts:
        if model_choices:
            for key in model_choices.keys():
                # Pre-generate hashes for all keys that would need them
                sanitized = key
                for char, replacement in SANITIZATION_MAP.items():
                    sanitized = sanitized.replace(char, replacement)

                if len(sanitized) > MAX_CALLBACK_DATA_LENGTH:
                    generate_callback_hash(key)


# --- Shared UI Components ---


def option_buttons(
    options: Dict[str, str],
    *,
    current_value: str,
    callback_prefix: str,
) -> list[tg_compat.CallbackButton]:
    """
    One callback button per option, with the current option checked.

    Each button sends `callback_prefix` followed by the sanitized option key;
    `unsanitize_callback_data` turns the part after the prefix back into the key.

    Args:
        options: Dict of {value: display_name}
        current_value: Currently selected value
        callback_prefix: Prefix for callback data
    """
    return [
        tg_compat.callback_button(
            f"✅ {display_name}" if key == current_value else display_name,
            f"{callback_prefix}{sanitize_callback_data(key)}",
        )
        for key, display_name in options.items()
    ]


async def present_options(
    event,
    *,
    title: str,
    options: Dict[str, str],
    current_value: str,
    callback_prefix: str,
    awaiting_key: str,
    n_cols: int = 2,
    awaiting_users_dict: Dict = None,
    is_bot: bool = None,
):
    """
    Present options to user as buttons (bot) or text menu (userbot).

    Args:
        event: Telethon event object
        title: Menu title
        options: Dict of {value: display_name}
        current_value: Currently selected value
        callback_prefix: Prefix for callback data
        awaiting_key: Key for userbot input tracking
        n_cols: Number of columns for buttons
        awaiting_users_dict: Dict to track pending inputs (required for userbot)
        is_bot: Whether running as bot (if None, will be determined)
    """
    user_id = event.sender_id

    # Determine if we're running as a bot
    if is_bot is None:
        # is_bot = await event.client.is_bot()
        is_bot = borg._is_bot

    if is_bot:
        # Bot mode: show buttons
        buttons = option_buttons(
            options,
            current_value=current_value,
            callback_prefix=callback_prefix,
        )

        title_bold = title if title.startswith("**") else f"**{title}**"
        await event.reply(
            f"{BOT_META_INFO_PREFIX}{title_bold}",
            buttons=util.build_menu(buttons, n_cols=n_cols),
            parse_mode="md",
        )
    else:
        # Userbot mode: show text menu
        if awaiting_users_dict is None:
            raise ValueError("awaiting_users_dict is required for userbot mode")

        option_keys = list(options.keys())
        menu_text = [f"**{title}**\n"]
        for i, key in enumerate(option_keys):
            display_name = options[key]
            prefix = "✅ " if key == current_value else ""
            menu_text.append(f"{i + 1}. {prefix}{display_name}")
        menu_text.append("\nPlease reply with the number of your choice.")
        menu_text.append("(Type `cancel` to stop.)")

        awaiting_users_dict[user_id] = {
            "type": awaiting_key,
            "keys": option_keys,
        }
        await event.reply(f"{BOT_META_INFO_PREFIX}\n".join(menu_text), parse_mode="md")
