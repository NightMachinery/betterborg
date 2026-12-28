from pynight.common_icecream import ic
import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import traceback
import uuid
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field
from telethon import events

from uniborg import bot_util
from uniborg import (
    bot_util,
    callback_util,
    llm_db,
    llm_util,
    request_limits,
    topics,
    tts_util,
    util,
)
from uniborg.storage import UserStorage

# --- Bot Configuration ---

STORAGE_PURPOSE = "tts_bot_preferences"

# Logging configuration
LOG_DIR = Path(os.path.expanduser("~/.borg/tts_bot/log/"))
LOG_DIR.mkdir(parents=True, exist_ok=True)
BOT_COMMANDS = [
    {"command": "start", "description": "Onboard and set API key"},
    {"command": "help", "description": "Show help and instructions"},
    {"command": "setgeminikey", "description": "Set or update your Gemini API key"},
    {"command": "geminivoice", "description": "Choose a default voice for TTS"},
    {"command": "model", "description": "Choose a default TTS model"},
]


# --- Preference Management ---


class UserPrefs(BaseModel):
    """Pydantic model for type-safe user preferences for the TTS Bot."""

    voice: str = Field(default=tts_util.DEFAULT_VOICE)
    model: str = Field(default="gemini-2.5-flash-preview-tts")


class UserManager:
    """High-level manager for user preferences."""

    def __init__(self):
        self.storage = UserStorage(purpose=STORAGE_PURPOSE)

    def get_prefs(self, user_id: int) -> UserPrefs:
        data = self.storage.get(user_id)
        return UserPrefs.model_validate(data or {})

    def set_voice(self, user_id: int, voice: str):
        prefs = self.get_prefs(user_id)
        prefs.voice = voice
        self.storage.set(user_id, prefs.model_dump())

    def set_model(self, user_id: int, model: str):
        prefs = self.get_prefs(user_id)
        prefs.model = model
        self.storage.set(user_id, prefs.model_dump())


user_manager = UserManager()


# --- Core Logic ---


TEXT_EXTENSIONS = {".txt", ".md", ".py", ".json", ".xml", ".log", ".csv"}
#: Per request. Speech reads at most `tts_util.TTS_MAX_LENGTH` characters.
FILES_MAX_BYTES = 2 * request_limits.MB


async def _get_text_from_files(
    all_messages: list, temp_dir: Path
) -> tuple[str, list[str]]:
    """
    Downloads the text files of a list of messages, up to FILES_MAX_BYTES, and extracts their content.
    Returns the combined text and a list of warnings for ignored files.
    """
    text_content_parts = []
    warnings = []
    budget = request_limits.MediaBudget(FILES_MAX_BYTES)

    for message in all_messages:
        file = message.file
        if not file:
            continue
        filename = request_limits.safe_file_name(
            file.name or f"file{file.ext or ''}"
        ).replace("`", "'")
        if Path(filename).suffix.lower() not in TEXT_EXTENSIONS:
            warnings.append(f"Ignored non-text file: `{filename}`")
            continue
        if not budget.take(message):
            warnings.append(
                f"Ignored `{filename}`: I read at most "
                f"{FILES_MAX_BYTES // request_limits.MB} MB of files per request."
            )
            continue
        try:
            file_path_str = await message.download_media(file=temp_dir)
            if not file_path_str:
                continue
            file_text = Path(file_path_str).read_text(
                encoding="utf-8", errors="replace"
            )
            text_content_parts.append(f"File: {filename}\n``````\n{file_text}\n``````")
        except Exception:
            traceback.print_exc()
            warnings.append(f"Could not read `{filename}`")

    return "\n\n".join(text_content_parts), warnings


async def _log_tts_generation(
    event, prefs: UserPrefs, text_input: str, audio_file_generated: bool
):
    """Formats and writes the TTS generation log to a user-specific file."""
    try:
        user = await event.get_sender()
        user_id = user.id
        first_name = user.first_name or ""
        last_name = user.last_name or ""
        username = user.username or "N/A"
        full_name = f"{first_name} {last_name}".strip()

        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        unique_id = uuid.uuid4().hex
        log_filename = f"{timestamp}_{unique_id}.txt"

        user_log_dir = LOG_DIR / str(user_id)
        user_log_dir.mkdir(exist_ok=True)
        log_file_path = user_log_dir / log_filename

        # Log prefs object as JSON
        prefs_dict = prefs.model_dump()
        prefs_json = json.dumps(prefs_dict, indent=2)

        log_parts = [
            f"Date: {timestamp}",
            f"User ID: {user_id}",
            f"Name: {full_name}",
            f"Username: @{username}",
            "--- Preferences ---",
            prefs_json,
            "--- TTS Generation ---",
            f"\n[User Text Input]:",
            text_input,
            f"\n[Generation Result]:",
            f"Audio file generated: {'Yes' if audio_file_generated else 'No'}",
        ]

        with open(log_file_path, "w", encoding="utf-8") as f:
            f.write("\n".join(log_parts))
    except Exception as e:
        print(f"Failed to write TTS generation log for user {event.sender_id}: {e}")
        traceback.print_exc()


# --- Event and Command Handlers ---


#: How far up a reply chain the bot reads; each step is a request to Telegram.
MAX_ANCESTORS = 30
SPEECH_SLOTS = request_limits.UserSlots(2)


async def message_handler(event, *, log_p=True):
    """Main handler for generating TTS from user messages and files."""
    if not event.text:
        #: This skips messages in a group that are file-only.
        #: It also conveniently skips file-only messages in general, which will allow the user to reply to them and specify their instructions and style.
        return

    if event.text.startswith("/"):
        return
    if llm_db.is_awaiting_key(event.sender_id):
        return

    api_key = llm_db.get_api_key(user_id=event.sender_id, service="gemini")
    if not api_key:
        await llm_db.request_api_key_message(event, "gemini")
        return

    group_id = event.grouped_id
    if group_id:
        if group_id in bot_util.PROCESSED_GROUP_IDS:
            return
        bot_util.PROCESSED_GROUP_IDS.add(group_id)
        await asyncio.sleep(0.2)

    status_message = await event.reply("Processing...")
    slot = (
        contextlib.nullcontext()
        if await util.isAdmin(event)
        else SPEECH_SLOTS.wait(event.sender_id)
    )
    async with slot:
        await _speak(
            event, api_key=api_key, status_message=status_message, log_p=log_p
        )


async def _speak(event, *, api_key, status_message, log_p):
    """Reads out the text of EVENT and of what it replies to."""
    group_id = event.grouped_id
    temp_dir = Path(tempfile.mkdtemp(prefix="tts_bot_"))
    ogg_file_path = None

    try:
        # Build the list of initial messages by walking up the entire reply chain
        initial_messages = [event.message]
        if event.is_reply:
            try:
                message = event.message
                while (
                    message
                    and (reply_id := topics.reply_id_here(message))
                    and len(initial_messages) <= MAX_ANCESTORS
                ):
                    message = await event.client.get_messages(
                        event.chat_id, ids=reply_id
                    )
                    if message:
                        initial_messages.append(message)
            except Exception as e:
                print(f"TTS Bot: Could not fetch full reply chain: {e}")

        # Expand to include all messages in media groups and sort chronologically
        all_messages_to_process = await bot_util.expand_and_sort_messages_with_groups(
            event, initial_messages
        )

        # Start with the current message's text (the instructions)
        final_text = event.text

        # Append text from all other messages in chronological order
        past_messages_text = [
            msg.text
            for msg in all_messages_to_process
            if msg.id != event.id and msg.text and not msg.text.startswith("/")
        ]
        if past_messages_text:
            final_text += "\n\n" + "\n\n".join(past_messages_text)

        # Extract text from any attached text files from all messages and append it
        file_text, warnings = await _get_text_from_files(
            all_messages_to_process, temp_dir
        )
        if file_text:
            final_text = f"{final_text}\n\n{file_text}".strip()

        if not final_text.strip():
            await status_message.edit("No text found in your message or text files.")
            if warnings:
                await event.reply(
                    f"**Note:**\n" + "\n".join(f"- {w}" for w in warnings)
                )
            return

        final_text, truncated = tts_util.truncate_text_for_tts(final_text)
        if truncated:
            warnings.append(
                f"I read only the first {tts_util.TTS_MAX_LENGTH} characters."
            )

        await status_message.edit("Generating audio...")
        user_prefs = user_manager.get_prefs(event.sender_id)
        ogg_file_path = await tts_util.generate_tts_audio(
            text=final_text,
            voice=user_prefs.voice,
            model=user_prefs.model,
            api_key=api_key,
            user_id=event.sender_id,
            template_mode=False,
        )

        async with borg.action(event.chat, "audio") as action:
            await event.client.send_file(
                event.chat_id, ogg_file_path, voice_note=True, reply_to=event.id
            )
        await status_message.delete()
        if warnings:
            await event.reply(f"**Note:**\n" + "\n".join(f"- {w}" for w in warnings))

        # Log the interaction if logging is enabled
        if log_p:
            await _log_tts_generation(event, user_prefs, final_text, True)

    except Exception as e:
        await status_message.delete()
        await tts_util.handle_tts_error(
            event=event, exception=e, service="gemini", secrets=(api_key,)
        )
        traceback.print_exc()
    finally:
        if group_id:
            bot_util.PROCESSED_GROUP_IDS.discard(group_id)
        if ogg_file_path and os.path.exists(ogg_file_path):
            await util.async_remove_file(ogg_file_path)
        if temp_dir.exists():
            await util.async_remove_dir(str(temp_dir))


async def help_handler(event):
    """Provides help information."""
    help_text = """
**TTS Bot Help**

I convert text into high-quality speech using Google's Gemini models.

**How to Use:**
1.  **Set API Key:** You need a free Gemini API key. Use /setgeminikey to add yours.
2.  **Send Text:** Send me any message, and I'll read it back to you.
3.  **Attach Files:** You can also attach text files (`.txt`, `.md`, etc.). I will read the text from your message first, then the content of each file.
4.  **Choose a Voice:** Use the /geminivoice command to select from a variety of voices.

**Commands:**
- `/start`: Set up your API key.
- `/help`: Show this message.
- `/setgeminikey`: Add or update your Gemini API key.
- `/geminivoice`: Choose a default TTS voice.
- `/model`: Choose a default TTS model.
"""
    await event.reply(help_text, link_preview=False)


async def set_key_handler(event):
    """Delegates to the shared API key setting command."""
    await llm_db.handle_set_key_command(event, "gemini")


async def key_submission_handler(event):
    """Delegates plain-text key submission to the shared handler."""
    await llm_db.handle_key_submission(
        event, success_msg="You can now use the TTS bot."
    )


def _voice_options() -> dict[str, str]:
    return {name: f"{name}: {desc}" for name, desc in tts_util.GEMINI_VOICES.items()}


def _menu_choice(event) -> str:
    """The option key a menu button sent, after its `prefix_`."""
    #: `present_options` and `option_buttons` sanitize the key, and hash any
    #: long one such as `gemini-2.5-flash-preview-tts`.
    return bot_util.unsanitize_callback_data(
        event.data.decode("utf-8").split("_", 1)[1]
    )


async def gemini_voice_handler(event):
    """Presents the voice selection menu."""
    current_voice = user_manager.get_prefs(event.sender_id).voice
    await bot_util.present_options(
        event,
        title="**Choose a TTS Voice**",
        options=_voice_options(),
        current_value=current_voice,
        callback_prefix="voice_",
        awaiting_key="voice_selection",
        n_cols=3,
    )


async def gemini_model_handler(event):
    """Presents the TTS model selection menu."""
    current_model = user_manager.get_prefs(event.sender_id).model
    await bot_util.present_options(
        event,
        title="**Choose a TTS Model**",
        options=tts_util.TTS_MODELS,
        current_value=current_model,
        callback_prefix="model_",
        awaiting_key="model_selection",
        n_cols=2,
    )


@callback_util.hold_bare_answers
async def voice_callback_handler(event):
    """Handles the user's voice selection from the inline keyboard."""
    voice = _menu_choice(event)
    if voice not in tts_util.GEMINI_VOICES:
        await event.answer(
            "That voice is no longer offered. Send /geminivoice again.", alert=True
        )
        return
    user_manager.set_voice(event.sender_id, voice)
    buttons = bot_util.option_buttons(
        _voice_options(),
        current_value=voice,
        callback_prefix="voice_",
    )
    try:
        await event.edit(buttons=util.build_menu(buttons, n_cols=3))
    except Exception:
        pass
    await event.answer(f"Voice set to {voice}")


@callback_util.hold_bare_answers
async def model_callback_handler(event):
    """Handles the user's model selection from the inline keyboard."""
    model = _menu_choice(event)
    if model not in tts_util.TTS_MODELS:
        await event.answer(
            "That model is no longer offered. Send /model again.", alert=True
        )
        return
    user_manager.set_model(event.sender_id, model)
    buttons = bot_util.option_buttons(
        tts_util.TTS_MODELS,
        current_value=model,
        callback_prefix="model_",
    )
    try:
        await event.edit(buttons=util.build_menu(buttons, n_cols=2))
    except Exception:
        pass
    await event.answer(f"Model set to {model}")


# --- Initialization ---


def register_handlers():
    """Registers all event handlers for this plugin."""
    # Create start handler from the shared utility
    start_handler = llm_util.create_llm_start_handler(
        service="gemini",
        welcome_message=(
            "Hey! I turn your text (and attached text files) into speech using "
            "Google Gemini.\n\n"
            "• First, add your Gemini API key with /setgeminikey\n"
            "• Then send me any text or attach text files—I’ll reply with a voice note\n"
            "• Use /geminivoice to pick a default voice\n"
            "• Need details? /help"
        ),
        configured_message=(
            "You're all set; your Gemini API key is already saved.\n\n"
            "Send me text or attach text files and I’ll generate a voice note. "
            "Change the default voice anytime with /geminiVoice. For tips and commands, see /help."
        ),
    )

    # Register all handlers
    borg.on(bot_util.UserMessage(pattern=r"(?i)^/start\s*$", func=lambda e: e.is_private))(
        start_handler
    )
    borg.on(bot_util.UserMessage(pattern=r"(?i)^/help\s*$", func=lambda e: e.is_private))(
        help_handler
    )
    borg.on(
        bot_util.UserMessage(
            pattern=llm_db.gemini_api_key_command_pattern(),
            func=lambda e: e.is_private,
        )
    )(set_key_handler)
    borg.on(
        bot_util.UserMessage(
            func=lambda e: e.is_private
            and llm_db.is_awaiting_key(e.sender_id)
            and not e.text.startswith("/")
        )
    )(key_submission_handler)
    borg.on(
        bot_util.UserMessage(pattern=r"(?i)^/geminivoice\s*$", func=lambda e: e.is_private)
    )(gemini_voice_handler)
    borg.on(bot_util.UserMessage(pattern=r"(?i)^/model\s*$", func=lambda e: e.is_private))(
        gemini_model_handler
    )
    borg.on(events.CallbackQuery(pattern=b"voice_"))(voice_callback_handler)
    borg.on(events.CallbackQuery(pattern=b"model_"))(model_callback_handler)
    borg.on(
        bot_util.UserMessage(
            func=lambda e: e.is_private and (e.text or e.media) and not e.forward
        )
    )(message_handler)


async def initialize_tts_bot():
    """Initializes the bot by registering commands and handlers."""
    #: Lets model menus sent before a restart still resolve their hashed keys.
    bot_util.populate_callback_hash_map(tts_util.TTS_MODELS)
    await bot_util.register_bot_commands(borg, BOT_COMMANDS)
    register_handlers()


# Schedule the initialization to run on the bot's event loop
borg.loop.create_task(initialize_tts_bot())
