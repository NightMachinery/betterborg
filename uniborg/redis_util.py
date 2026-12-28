# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

"""
Centralized Redis utilities for BetterBorg.

This module provides a shared Redis connection and common operations
used across different plugins and utilities.
"""

from pynight.common_icecream import ic
import asyncio
import hashlib
import os
import time
from typing import Callable, Optional
import weakref
from datetime import datetime

try:
    import redis.asyncio as redis

    REDIS_AVAILABLE = True
except ImportError:
    redis = None
    REDIS_AVAILABLE = False

from . import redis_auth

# --- Configuration ---
#: Kept for compatibility. Connecting reads the environment afresh through
#: `redis_auth.settings_from_env`; see docs/redis.md.
REDIS_URL = os.environ.get("REDIS_URL", redis_auth.DEFAULT_REDIS_URL)
REDIS_EXPIRE_DURATION = int(
    os.environ.get("BORG_REDIS_EXPIRE_DURATION", "3600")
)  # 1 hour default
REDIS_LONG_EXPIRE_DURATION = int(
    os.environ.get("BORG_REDIS_LONG_EXPIRE_DURATION", "2592000")
)  # 1 month default
REDIS_VERY_LONG_EXPIRE_DURATION = int(
    os.environ.get("BORG_REDIS_VERY_LONG_EXPIRE_DURATION", "15552000")
)  # 6 months default
FALLBACK_TO_MEMORY = True  # Fallback to in-memory storage if Redis fails
#: After a failed connection attempt, `get_redis` returns None for this many
#: seconds without trying again, so an unreachable Redis costs one attempt per
#: window rather than one per call.
RECONNECT_BACKOFF_SECONDS = float(os.environ.get("BORG_REDIS_RECONNECT_BACKOFF", "30"))

# --- Connection Management ---
_redis_client: Optional["redis.Redis"] = None
_last_failure_at: Optional[float] = None
#: One lock per event loop: an asyncio.Lock belongs to the loop it first
#: waits on, and the tests run many loops.
_connect_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_background_tasks: set = set()


def _connect_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _connect_locks.get(loop)
    if lock is None:
        lock = _connect_locks[loop] = asyncio.Lock()
    return lock


def _in_backoff(now: float) -> bool:
    return (
        _last_failure_at is not None
        and now - _last_failure_at < RECONNECT_BACKOFF_SECONDS
    )


async def get_redis(
    *,
    settings: Optional["redis_auth.RedisAuthSettings"] = None,
    from_url: Optional[Callable] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Optional["redis.Redis"]:
    """Get or create the shared Redis connection.

    `settings` defaults to `redis_auth.settings_from_env()`, and `from_url` to
    `redis.asyncio.from_url`. The client is cached only once it has answered
    PING, so a failed attempt leaves nothing behind for later calls to trip on.
    """
    global _redis_client, _last_failure_at
    if not REDIS_AVAILABLE:
        return None
    if _redis_client is not None:
        return _redis_client
    if _in_backoff(clock()):
        return None

    async with _connect_lock():
        #: Whoever held the lock before us may have connected, or failed.
        if _redis_client is not None:
            return _redis_client
        if _in_backoff(clock()):
            return None

        try:
            connection = await redis_auth.connect(
                redis_auth.settings_from_env() if settings is None else settings,
                from_url=from_url or redis.from_url,
            )
        except Exception as e:
            _last_failure_at = clock()
            print(f"RedisUtil: Failed to connect to Redis: {e}")
            if not FALLBACK_TO_MEMORY:
                raise
            return None

        _redis_client = connection.client
        _last_failure_at = None
        print(f"RedisUtil: Connected to Redis via {connection.source}")
        if connection.warning:
            print(f"RedisUtil: Warning: {connection.warning}")
        return _redis_client


def note_error(e: BaseException) -> None:
    """Drop the shared client if `e` says Redis rejected its credentials.

    Redis forgets the bots' ACL user when it restarts, since nothing persists
    it, and from then on every reconnect fails authentication. Dropping the
    client makes the next `get_redis` connect afresh, which provisions the
    user again. Call this from every `except` around a Redis command.
    """
    global _redis_client
    if not isinstance(e, redis_auth.AuthenticationError):
        return
    client, _redis_client = _redis_client, None
    if client is None:
        return
    print("RedisUtil: Redis rejected our credentials; reconnecting on next use")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(redis_auth.close_quietly(client))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _report_failure(what: str, e: Exception) -> None:
    print(f"RedisUtil: {what}: {e}")
    note_error(e)


async def close_redis():
    """Close Redis connection if it exists."""
    global _redis_client
    if _redis_client:
        await _redis_client.aclose()
        _redis_client = None


# --- Key Generation Helpers ---


def chat_history_key(chat_id: int) -> str:
    """Redis key for chat history list."""
    return f"borg:history:chat:{chat_id}"


def message_lookup_key(message_id: int) -> str:
    """Redis key for the chat of a message of the ids that all private chats and
    small groups of an account share (supergroups and channels have their own)."""
    return f"borg:history:lookup:{message_id}"


def file_cache_key(file_id: str) -> str:
    """Redis key for file cache."""
    return f"borg:files:{file_id}"


def gemini_file_cache_key(file_id: str, user_id: int) -> str:
    """Redis key for Gemini File API name cache."""
    return f"borg:files:gemini:{user_id}:{file_id}"


def smart_context_key(user_id: int) -> str:
    """Redis key for smart context state."""
    return f"borg:smart_context:{user_id}"


def api_key_hash(api_key: str) -> str:
    """Short, stable hash of an API key, for Redis keys (never the raw key)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:32]


def model_unavailable_key(key_hash: str, model: str) -> str:
    """Redis key marking MODEL as refused to the API key whose hash is KEY_HASH."""
    return f"borg:model_unavailable:{key_hash}:{model}"


def gemini_search_disabled_key(key_hash: str, model: str) -> str:
    """Redis key marking that Google Search is refused to a (api key, model) pair."""
    return f"borg:gemini:nosearch:{key_hash}:{model}"


def gemini_cache_disabled_key(key_hash: str, model: str) -> str:
    """Redis key marking that context caching is disabled for a (api key, model) pair.

    Keyed by a hash of the API key (never the raw key) so the flag is correct under
    key rotation and shared keys, independent of which user issued the request.
    """
    return f"borg:gemini:nocache:{key_hash}:{model}"


# --- Common Redis Operations ---


async def set_with_expiry(key: str, value: str, *, expire_seconds: int = None) -> bool:
    """Set a key-value pair with optional expiration."""
    redis_client = await get_redis()
    if not redis_client:
        return False

    try:
        await redis_client.set(key, value, ex=expire_seconds or REDIS_EXPIRE_DURATION)
        return True
    except Exception as e:
        _report_failure(f"Failed to set key {key}", e)
        return False


async def get_and_renew(
    key: str, *, expire_seconds: int = None, renew: bool = True
) -> Optional[str]:
    """Get a value and renew its expiration if specified."""
    redis_client = await get_redis()
    if not redis_client:
        return None

    try:
        value = await redis_client.get(key)
        if value and renew:
            # Renew expiry on access
            await redis_client.expire(key, expire_seconds or REDIS_EXPIRE_DURATION)
        return value
    except Exception as e:
        _report_failure(f"Failed to get key {key}", e)
        return None


async def delete_key(key: str) -> bool:
    """Delete a key from Redis."""
    redis_client = await get_redis()
    if not redis_client:
        return False

    try:
        await redis_client.delete(key)
        return True
    except Exception as e:
        _report_failure(f"Failed to delete key {key}", e)
        return False


async def expire_key(key: str, *, expire_seconds: int = None) -> bool:
    """Set expiration time for a key."""
    redis_client = await get_redis()
    if not redis_client:
        return False

    try:
        await redis_client.expire(key, expire_seconds or REDIS_EXPIRE_DURATION)
        return True
    except Exception as e:
        _report_failure(f"Failed to set expiry for key {key}", e)
        return False


# --- Hash Operations (for file caching) ---


async def hset_with_expiry(
    key: str, field_values: dict, *, expire_seconds: int = None
) -> bool:
    """Set multiple hash fields with expiration."""
    redis_client = await get_redis()
    if not redis_client:
        return False

    try:
        pipe = redis_client.pipeline()
        for field, value in field_values.items():
            pipe.hset(key, field, value)
        pipe.expire(key, expire_seconds or REDIS_EXPIRE_DURATION)
        await pipe.execute()
        return True
    except Exception as e:
        _report_failure(f"Failed to set hash {key}", e)
        return False


async def hgetall_and_renew(
    key: str, *, expire_seconds: int = None, renew: bool = True
) -> Optional[dict]:
    """Get all hash fields and renew expiration if specified."""
    redis_client = await get_redis()
    if not redis_client:
        return None

    try:
        data = await redis_client.hgetall(key)
        if data and renew:
            # Renew expiry on access
            await redis_client.expire(key, expire_seconds or REDIS_EXPIRE_DURATION)
        return data if data else None
    except Exception as e:
        _report_failure(f"Failed to get hash {key}", e)
        return None


# --- Sorted Set Operations (for history) ---


async def zadd_with_limit_and_expiry(
    key: str, score_member_pairs: dict, *, limit: int = None, expire_seconds: int = None
) -> bool:
    """Add to sorted set with size limit and expiration."""
    redis_client = await get_redis()
    if not redis_client:
        return False

    try:
        pipe = redis_client.pipeline()
        # Add members
        pipe.zadd(key, score_member_pairs)
        # Maintain size limit by removing oldest entries
        if limit:
            pipe.zremrangebyrank(key, 0, -(limit + 1))
        # Set expiry
        pipe.expire(key, expire_seconds or REDIS_EXPIRE_DURATION)
        await pipe.execute()
        return True
    except Exception as e:
        _report_failure(f"Failed to add to sorted set {key}", e)
        return False


async def zrange_and_renew(
    key: str, start: int = 0, end: int = -1, *, expire_seconds: int = None
) -> list:
    """Get sorted set range and renew expiration."""
    redis_client = await get_redis()
    if not redis_client:
        return []

    try:
        data = await redis_client.zrange(key, start, end)
        if data:
            await redis_client.expire(key, expire_seconds or REDIS_EXPIRE_DURATION)
        return data
    except Exception as e:
        _report_failure(f"Failed to get sorted set range {key}", e)
        return []


# --- Utility Functions ---


def is_redis_available() -> bool:
    """Check if Redis is available for use."""
    return REDIS_AVAILABLE


def get_expire_duration() -> int:
    """Get the default expiration duration."""
    return REDIS_EXPIRE_DURATION


def get_long_expire_duration() -> int:
    """Get the long expiration duration (1 month)."""
    return REDIS_LONG_EXPIRE_DURATION


def get_very_long_expire_duration() -> int:
    """Get the very long expiration duration (6 months)."""
    return REDIS_VERY_LONG_EXPIRE_DURATION
