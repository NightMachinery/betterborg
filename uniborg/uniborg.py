# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
import asyncio
import importlib.util
import logging
import os
from pathlib import Path
import sys
import traceback
from icecream import ic
from pynight.common_icecream import ic

from telethon import TelegramClient
import telethon.utils
import telethon.events

from uniborg import (
    util,
    bot_util,
    history_util,
    llm_util,
    tts_util,
    llm_db,
    guest_util,
    #: It reads `borg_shell_streaming` on import, and refuses a value it does
    #: not know. Imported here so such a value stops startup: the shell
    #: plugin's own import of it would only get that plugin skipped.
    shell_settings,
    state_paths,
    telethon_compat,
    telethon_safety,
    topics,
    telegram_queue,
)
from .storage import Storage
from . import hacks
from .util import admins
from .constants import BOT_META_INFO_PREFIX

telethon_compat.register_telethon_schema_compat()

DEFAULT_API_ID = 6
DEFAULT_API_HASH = "eb06d4abfb49dc3eeb1aeb98ae0f581e"


def _get_env(name, default=None, cast=None):
    value = os.environ.get(name, default)
    if value in (None, ""):
        return default
    return cast(value) if cast else value


class Uniborg(
    guest_util.OutgoingTriggerGuardMixin,
    topics.TopicPlacementMixin,
    telegram_queue.TelegramQueueMixin,
    telethon_safety.DifferenceFallbackMixin,
    TelegramClient,
):
    #: Where log messages and alerts go; None when no chat could be resolved.
    log_chat = None

    #: What the Telegram safety nets have caught; set by `create`.
    safety_stats = None

    @classmethod
    async def create(
        cls,
        session,
        *,
        plugin_path="plugins",
        storage=None,
        bot_token=None,
        log_chat=None,
        topic_placement=None,
        **kwargs,
    ):
        kwargs = {
            "api_id": _get_env(
                "borg_api_id",
                _get_env("TELEGRAM_API_ID", DEFAULT_API_ID, cast=int),
                cast=int,
            ),
            "api_hash": _get_env(
                "borg_api_hash",
                _get_env("TELEGRAM_API_HASH", DEFAULT_API_HASH),
            ),
            **kwargs,
        }
        chat_queue = Path(plugin_path).name == "llm_chat_plugins"
        if chat_queue:
            # The scheduler, rather than Telethon's private sleeping loop,
            # owns flood waits. Bounded draft/guest transports stay separate.
            kwargs["flood_sleep_threshold"] = 0
        self = Uniborg(state_paths.session_path(session), **kwargs)
        self.telegram_queue = telegram_queue.TelegramQueue() if chat_queue else None
        # TODO: handle non-string session
        #
        # storage should be a callable accepting plugin name -> Storage object.
        # This means that using the Storage type as a storage would work too.
        self._name = session
        data_dir = (state_paths.run_dir() or Path()) / "data"
        self.storage = storage or (lambda n: Storage(data_dir / n))
        self._logger = logging.getLogger(session)
        self._plugins = {}
        self._plugin_path = plugin_path

        # This is a hack, please avert your eyes
        # We want this in order for the most recently added handler to take
        # precedence
        self._event_builders = hacks.ReverseList()

        #: Here rather than at import: the alert and the difference fallback
        #: need this client, and importing uniborg (tests, tools) must not
        #: patch Telethon. It still runs before `_async_init` first connects.
        self.safety_stats = telethon_safety.install_safety_nets(
            client=self,
            alert=self.send_log_alert,
        )
        #: Also before the first connect, so the first updates are filed too.
        self.topic_placement = topic_placement or topics.TopicPlacement()
        #: Read here so a typo in the switch stops startup, not a send.
        self.trigger_guard = guest_util.trigger_guard_enabled()

        await self._async_init(bot_token=bot_token)
        self.log_chat = await self._resolve_log_chat(log_chat)

        core_plugin = Path(__file__).parent / "_core.py"
        self.load_plugin_from_file(core_plugin)

        for p in Path().glob(f"{self._plugin_path}/*.py"):
            if p.stem.startswith("."):
                #: these are helper files used by other plugins, not plugins themselves
                #: `watch_plugins` also skips these files
                print(f"Skipping '{p.stem}' due to leading dot")
                continue

            try:
                self.load_plugin_from_file(p)
            except Exception:
                self._logger.exception(
                    "Failed to load plugin '%s' from %s; skipping it.",
                    p.stem,
                    p,
                )
        return self

    async def _resolve_log_chat(self, log_chat=None):
        """The input entity of LOG_CHAT, else of the first admin that resolves.

        A userbot falls back to its own Saved Messages. A bot cannot write to
        itself, and only reaches an admin whose user ID Telegram resolves for it.
        """
        if log_chat:
            try:
                #: A bot cannot look up a phone number; IDs must be integers.
                target = int(log_chat)
            except ValueError:
                target = log_chat
            try:
                return await self.get_input_entity(target)
            except Exception as exc:
                print(f"Could not open the log chat {log_chat!r}: {exc}")
        if not await self.is_bot():
            return await self.get_input_entity("me")
        for admin in admins:
            try:
                return await self.get_input_entity(admin)
            except Exception:
                continue
        print(
            "No log chat: no admin could be resolved. Set the env var "
            "'borg_log_chat' to receive log messages and alerts."
        )
        return None

    async def _async_init(self, **kwargs):
        await self.start(**kwargs)

        self.me = await self.get_me()
        self.uid = telethon.utils.get_peer_id(self.me)

        # Inject borg instance into core modules
        core_modules = [
            util,
            bot_util,
            history_util,
            llm_util,
            tts_util,
            llm_db,
        ]
        for module in core_modules:
            module.borg = self

        # Cache bot information for plugin injection
        self._is_bot = await self.is_bot()
        self._bot_id = self.me.id
        self._bot_username = f"@{self.me.username}" if self.me.username else None

    async def send_log_alert(self, text):
        """Posts an alert to the log chat (the admins), if there is one.

        Callers (`telethon_safety`, the Codex alias refresh) have already
        logged the event, so a missing log chat or a failed send is only
        logged.
        """
        if self.log_chat is None:
            return
        try:
            await self.send_message(self.log_chat, f"{BOT_META_INFO_PREFIX}{text}")
        except Exception:
            self._logger.warning(
                "Could not send an alert to the log chat", exc_info=True
            )

    def load_plugin(self, shortname):
        self.load_plugin_from_file(f"{self._plugin_path}/{shortname}.py")

    def load_plugin_from_file(self, path):
        path = Path(path)
        shortname = path.stem  # removes extension and dirname

        if shortname == "timetracker":
            if self.me.bot == False:
                self._logger.info(
                    f"{shortname}: skipped loading (the logged-in user is not a bot)"
                )
                return

        name = f"_UniborgPlugins.{self._name}.{shortname}"

        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create import spec for plugin {path}")
        mod = importlib.util.module_from_spec(spec)

        mod.borg = self
        mod.logger = logging.getLogger(shortname)
        mod.storage = self.storage(f"{self._name}/{shortname}")

        try:
            spec.loader.exec_module(mod)
        except Exception:
            self.remove_events_of_mod(name)
            raise
        self._plugins[shortname] = mod
        self._logger.info(f"Successfully loaded plugin {shortname}")

    def remove_events_of_mod(self, mod_name):
        """Remove all event handlers belonging to a specific module."""
        for i in reversed(range(len(self._event_builders))):
            ev, cb = self._event_builders[i]
            if cb.__module__ == mod_name:
                del self._event_builders[i]

    def remove_plugin(self, shortname):
        name = self._plugins[shortname].__name__
        self.remove_events_of_mod(name)
        del self._plugins[shortname]
        self._logger.info(f"Removed plugin {shortname}")

    async def reload_plugin(self, shortname: str, chat=None):
        chat = chat or self.log_chat
        logger = self._logger
        path = Path(shortname)
        if path.is_file():
            shortname = path.stem
        try:
            if shortname in self._plugins:
                if shortname == "timetracker":
                    # ic(self._plugins["timetracker"])
                    # ic(self._plugins["timetracker"].reload_tt_prepare)

                    await self._plugins["timetracker"].reload_tt_prepare()

                self.remove_plugin(shortname)
            self.load_plugin(shortname)

            await self.send_message(
                chat,
                f"{BOT_META_INFO_PREFIX}# Successfully (re)loaded plugin {shortname}",
            )
        except Exception as e:
            tb = traceback.format_exc()
            logger.warning(f"Failed to (re)load plugin '{shortname}': {tb}")
            if chat:
                await self.send_message(
                    chat,
                    f"{BOT_META_INFO_PREFIX}# Failed to (re)load plugin '{shortname}': {e}",
                )

    def await_event(self, event_matcher, filter=None):
        fut = asyncio.Future()

        @self.on(event_matcher)
        async def cb(event):
            try:
                if filter is None or await filter(event):
                    fut.set_result(event)
            except telethon.events.StopPropagation:
                fut.set_result(event)
                raise

        fut.add_done_callback(lambda _: self.remove_event_handler(cb, event_matcher))

        return fut
