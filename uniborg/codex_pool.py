"""Codex device accounts in a personal (user_id) or shared (None) pool.

The order, per-account records and quota memory are scoped to one pool.
See docs/codex_pool.md for layout and rotation.

Each pool is codexsub's `Pool` (shared with other apps) over the pool's
directory; this module keeps BetterBorg's functions, wording, the migration of
the old single personal account, and the Redis-backed usage-limit memory.
"""

from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from codexsub.pool import Account, Pool
from uniborg import chatgpt_plan, codex_device, openai_providers, redis_util

NO_ACCOUNT = (
    "No shared Codex account is logged in. A bot admin can add one with "
    "/Codex_Login in the chat bot's private chat."
)
LAPSED = (
    "The shared Codex login of {label} has lapsed. "
    "A bot admin can renew it with /Codex_Login."
)

#: Which accounts are over their usage limit, shared by every process.
SPENT = openai_providers.QuotaMemory(get_redis=redis_util.get_redis)


def _root() -> Path:
    return Path.home() / ".borg" / "codex-pool"


def _directory(user_id):
    return _root() if user_id is None else chatgpt_plan._path(user_id).with_suffix("")


def _quota_key(account_id, user_id):
    return account_id if user_id is None else f"personal:{user_id}:{account_id}"


class _Spent:
    """`SPENT` as codexsub's `SpentMemory` for one pool, looked up on each call."""

    def __init__(self, user_id):
        self.user_id = user_id

    async def mark(self, account_id: str, until: Optional[datetime]) -> None:
        await SPENT.mark_codex_spent(
            until, account=_quota_key(account_id, self.user_id)
        )

    async def until(self, account_id: str) -> Optional[datetime]:
        return await SPENT.codex_spent_until(
            account=_quota_key(account_id, self.user_id)
        )


def _pool(user_id=None, *, verify=None) -> Pool:
    #: Built per call, so the root, claims check and refresh follow patches.
    personal = user_id is not None
    return Pool(
        _directory(user_id),
        spent=_Spent(user_id),
        verify=verify or (lambda payload: codex_device.verified_claims(payload)),
        refresh=lambda record: codex_device.refresh(record),
        no_account=codex_device.CONNECT_NEEDED if personal else NO_ACCOUNT,
        lapsed=codex_device.CONNECT_NEEDED if personal else LAPSED,
    )


def _account_path(account_id: str, user_id=None) -> Path:
    return _pool(user_id).account_path(account_id)


def _order_path(user_id=None) -> Path:
    return _pool(user_id).order_path


def _order(user_id=None) -> List[str]:
    return _pool(user_id)._order()


def _migrate(user_id):
    """Moves the user's old single device login into their personal pool."""
    legacy = chatgpt_plan._path(user_id)
    if not legacy.is_file():
        return
    with chatgpt_plan._locked(legacy):
        record = chatgpt_plan._read(legacy) or {}
        if record.get("mode") != "codex-device":
            return
        account_id = record["account_id"]
        path = _account_path(account_id, user_id)
        with chatgpt_plan._locked(_order_path(user_id)):
            with chatgpt_plan._locked(path):
                if not path.exists():
                    chatgpt_plan._write(path, {**record, "owner_id": user_id})
            order = _order(user_id)
            if account_id not in order:
                chatgpt_plan._write(_order_path(user_id), order + [account_id])
            legacy.unlink()


def accounts(user_id=None) -> List[Account]:
    """The pool's accounts, in the order they are tried."""
    if user_id is not None:
        _migrate(user_id)
    return _pool(user_id).accounts()


def add(*, owner_id: int, payload: dict, user_id=None, previous_login=None) -> Account:
    """Adds the account a device login returned, or renews it when present.

    A renewed account keeps its place in the order.
    """
    claims = codex_device.verified_claims(payload)
    pool = _pool(user_id, verify=lambda _payload: claims)
    if user_id is None:
        return pool.add(payload, owner_id=owner_id)
    if user_id != owner_id:
        raise ValueError("Personal pool owner mismatch.")
    _migrate(user_id)
    legacy = chatgpt_plan._path(user_id)
    with chatgpt_plan._locked(legacy):
        preview = chatgpt_plan._read(legacy)
        if chatgpt_plan._connection_identity(preview) != (previous_login or {}):
            raise chatgpt_plan.PlanError("Another operation changed this connection. Start again.")
        if preview and preview.get("subject") != claims.subject:
            raise chatgpt_plan.PlanError("Disconnect the previous ChatGPT account first.")
        account = pool.add(payload, owner_id=owner_id)
        if preview:
            legacy.unlink()
        return account


def remove(account_id: str, user_id=None) -> bool:
    """Forget a single account locally."""
    return bool(_take(account_id, user_id))


def _take(account_id, user_id):
    """Removes ACCOUNT_ID and returns its record; None when it was not in the order."""
    path = _account_path(account_id, user_id)
    with chatgpt_plan._locked(_order_path(user_id)):
        order = _order(user_id)
        if account_id not in order:
            return None
        chatgpt_plan._write(
            _order_path(user_id), [item for item in order if item != account_id]
        )
        with chatgpt_plan._locked(path):
            record = chatgpt_plan._read(path)
            path.unlink(missing_ok=True)
    return record


def move_to_top(account_id: str, user_id=None) -> None:
    """Tries ACCOUNT_ID first from now on."""
    _pool(user_id).move_to_top(account_id)


def credentials(account_id: str, user_id=None) -> Tuple[str, str]:
    """ACCOUNT_ID's bearer token and account id, refreshed when near expiry.

    Raises `chatgpt_plan.PlanError` when the account is gone or its login has
    lapsed.
    """
    return _pool(user_id).credentials(account_id)


# --- Usage limits ---


async def mark_spent(account_id: str, until: Optional[datetime], user_id=None) -> None:
    await _pool(user_id).mark_spent(account_id, until)


async def spent_until(account_id: str, user_id=None) -> Optional[datetime]:
    return await _pool(user_id).spent_until(account_id)


async def active(user_id=None, *, exclude: Iterable[str] = ()) -> Optional[Account]:
    """The account requests use now: the first one not known to be spent."""
    if user_id is not None:
        _migrate(user_id)
    return await _pool(user_id).active(exclude=exclude)


async def earliest_reset(user_id=None) -> Optional[datetime]:
    """When the first spent account frees up; None when one is free now."""
    if user_id is not None:
        _migrate(user_id)
    return await _pool(user_id).earliest_reset()
