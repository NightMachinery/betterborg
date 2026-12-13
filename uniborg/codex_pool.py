"""The shared Codex accounts that admins log in through the bot (docs/codex_pool.md).

Every request that runs on Codex without a personal plan uses the pool. It
sticks to the first account in the pool's order that is not known to be over
its usage limit, so that account's prompt cache stays warm, and moves to the
next one only when the backend says the current one is spent
(`codex_util.stream_codex_response`). Codex as a whole counts as spent only
when every account is.

Each account is a device-login record, as `codex_device` writes for personal
plans, in its own file under `~/.borg/codex-pool/` (mode 0600, in a 0700
directory). `order.json` holds the account ids in the order they are tried.
Which accounts are spent, and until when, is kept in Redis, so every bot
process agrees.
"""

from dataclasses import dataclass
from datetime import datetime
import re
import time
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from uniborg import chatgpt_plan, codex_device, openai_providers, redis_util

NO_ACCOUNT = (
    "No shared Codex account is logged in. A bot admin can add one with "
    "/Codex_Login in the chat bot's private chat."
)
_ACCOUNT_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")

#: Which accounts are over their usage limit, shared by every process.
SPENT = openai_providers.QuotaMemory(get_redis=redis_util.get_redis)


def _root() -> Path:
    return Path.home() / ".borg" / "codex-pool"


def _account_path(account_id: str) -> Path:
    if not _ACCOUNT_ID.fullmatch(account_id or ""):
        raise ValueError("Not a Codex account id.")
    return _root() / f"{account_id}.json"


def _order_path() -> Path:
    return _root() / "order.json"


@dataclass(frozen=True)
class Account:
    """A pool account, without its credentials."""

    account_id: str
    #: The admin who logged it in.
    owner_id: int
    email: Optional[str] = None
    plan_type: Optional[str] = None
    added_at: float = 0.0

    @property
    def label(self) -> str:
        name = self.email or f"account {self.account_id[:8]}"
        return f"{name} ({self.plan_type})" if self.plan_type else name


def _order() -> List[str]:
    order = chatgpt_plan._read(_order_path()) or []
    return [item for item in order if isinstance(item, str)]


def _account(account_id: str, record: dict) -> Account:
    return Account(
        account_id,
        record.get("owner_id", 0),
        record.get("email"),
        record.get("plan_type"),
        record.get("added_at", 0.0),
    )


def accounts() -> List[Account]:
    """The pool's accounts, in the order they are tried."""
    found = []
    for account_id in _order():
        try:
            record = chatgpt_plan._read(_account_path(account_id))
        except (ValueError, chatgpt_plan.PlanError):
            continue
        if record:
            found.append(_account(account_id, record))
    return found


def add(*, owner_id: int, payload: dict) -> Account:
    """Adds the account a device login returned, or renews it when present.

    A renewed account keeps its place in the order.
    """
    claims = codex_device.verified_claims(payload)
    path = _account_path(claims.account_id)
    with chatgpt_plan._locked(_order_path()):
        with chatgpt_plan._locked(path):
            previous = chatgpt_plan._read(path) or {}
            record = codex_device._record(
                payload,
                {
                    "mode": "codex-device",
                    "subject": claims.subject,
                    "account_id": claims.account_id,
                    "client_id": codex_device.CLIENT_ID,
                    "owner_id": owner_id,
                    "email": claims.email,
                    "plan_type": claims.plan_type,
                    "added_at": previous.get("added_at") or time.time(),
                },
            )
            chatgpt_plan._write(path, record)
        order = _order()
        if claims.account_id not in order:
            chatgpt_plan._write(_order_path(), order + [claims.account_id])
    return _account(claims.account_id, record)


def remove(account_id: str) -> bool:
    """Logs ACCOUNT_ID out of the pool; False when it was not in it."""
    path = _account_path(account_id)
    with chatgpt_plan._locked(_order_path()):
        order = _order()
        present = account_id in order or path.exists()
        chatgpt_plan._write(
            _order_path(), [item for item in order if item != account_id]
        )
        with chatgpt_plan._locked(path):
            path.unlink(missing_ok=True)
    return present


def move_to_top(account_id: str) -> None:
    """Tries ACCOUNT_ID first from now on."""
    with chatgpt_plan._locked(_order_path()):
        order = _order()
        if account_id not in order:
            raise ValueError("That account is not in the pool.")
        order.remove(account_id)
        chatgpt_plan._write(_order_path(), [account_id] + order)


def credentials(account_id: str) -> Tuple[str, str]:
    """ACCOUNT_ID's bearer token and account id, refreshed when near expiry.

    Raises `chatgpt_plan.PlanError` when the account is gone or its login has
    lapsed; an admin then logs it in again.
    """
    path = _account_path(account_id)
    with chatgpt_plan._locked(path):
        record = chatgpt_plan._read(path)
        if not record:
            raise chatgpt_plan.PlanError(NO_ACCOUNT)
        if float(record["expires_at"]) <= time.time() + 30:
            try:
                record = codex_device.refresh(record)
            except chatgpt_plan.PlanError:
                raise chatgpt_plan.PlanError(
                    f"The shared Codex login of {_account(account_id, record).label} "
                    "has lapsed. A bot admin can renew it with /Codex_Login."
                ) from None
            chatgpt_plan._write(path, record)
        return record["access_token"], record["account_id"]


# --- Usage limits ---


async def mark_spent(account_id: str, until: Optional[datetime]) -> None:
    await SPENT.mark_codex_spent(until, account=account_id)


async def spent_until(account_id: str) -> Optional[datetime]:
    return await SPENT.codex_spent_until(account=account_id)


async def active(*, exclude: Iterable[str] = ()) -> Optional[Account]:
    """The account requests use now: the first one not known to be spent."""
    excluded = set(exclude)
    for account in accounts():
        if account.account_id in excluded:
            continue
        if await spent_until(account.account_id) is None:
            return account
    return None


async def earliest_reset() -> Optional[datetime]:
    """When the first spent account frees up; None when one is free now."""
    resets = []
    for account in accounts():
        until = await spent_until(account.account_id)
        if until is None:
            return None
        resets.append(until)
    return min(resets, default=None)
