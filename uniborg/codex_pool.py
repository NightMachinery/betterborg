"""Codex device accounts in a personal (user_id) or shared (None) pool.

The order, per-account records and quota memory are scoped to one pool.
See docs/codex_pool.md for layout and rotation.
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


def _directory(user_id):
    return _root() if user_id is None else chatgpt_plan._path(user_id).with_suffix("")


def _account_path(account_id: str, user_id=None) -> Path:
    if account_id == "order" or not _ACCOUNT_ID.fullmatch(account_id or ""):
        raise ValueError("Not a Codex account id.")
    return _directory(user_id) / f"{account_id}.json"


def _order_path(user_id=None) -> Path:
    return _directory(user_id) / "order.json"


@dataclass(frozen=True)
class Account:
    """A pool account, without its credentials."""

    account_id: str
    #: The user who logged it in.
    owner_id: int
    email: Optional[str] = None
    plan_type: Optional[str] = None
    added_at: float = 0.0

    @property
    def label(self) -> str:
        name = self.email or f"account {self.account_id[:8]}"
        return f"{name} ({self.plan_type})" if self.plan_type else name


def _order(user_id=None) -> List[str]:
    order = chatgpt_plan._read(_order_path(user_id)) or []
    return [item for item in order if isinstance(item, str)]


def _account(account_id: str, record: dict) -> Account:
    return Account(
        account_id,
        record.get("owner_id", 0),
        record.get("email"),
        record.get("plan_type"),
        record.get("added_at", 0.0),
    )


def _append(account_id, user_id):
    order = _order(user_id)
    if account_id not in order:
        chatgpt_plan._write(_order_path(user_id), order + [account_id])


def _migrate(user_id):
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
            _append(account_id, user_id)
            legacy.unlink()


def accounts(user_id=None) -> List[Account]:
    """The pool's accounts, in the order they are tried."""
    if user_id is not None:
        _migrate(user_id)
    found = []
    for account_id in _order(user_id):
        try:
            record = chatgpt_plan._read(_account_path(account_id, user_id))
        except (ValueError, chatgpt_plan.PlanError):
            continue
        if record:
            found.append(_account(account_id, record))
    return found


def add(*, owner_id: int, payload: dict, user_id=None, previous_login=None) -> Account:
    """Adds the account a device login returned, or renews it when present.

    A renewed account keeps its place in the order.
    """
    claims = codex_device.verified_claims(payload)
    if user_id is None:
        return _store(owner_id, payload, claims, None)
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
        account = _store(owner_id, payload, claims, user_id)
        if preview:
            legacy.unlink()
        return account


def _store(owner_id, payload, claims, user_id):
    path = _account_path(claims.account_id, user_id)
    with chatgpt_plan._locked(_order_path(user_id)):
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
        _append(claims.account_id, user_id)
    return _account(claims.account_id, record)


def remove(account_id: str, user_id=None) -> bool:
    """Forget a single account locally."""
    return bool(_take(account_id, user_id))


def _take(account_id, user_id):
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
    with chatgpt_plan._locked(_order_path(user_id)):
        order = _order(user_id)
        if account_id not in order:
            raise ValueError("That account is not in the pool.")
        order.remove(account_id)
        chatgpt_plan._write(_order_path(user_id), [account_id] + order)


def credentials(account_id: str, user_id=None) -> Tuple[str, str]:
    """ACCOUNT_ID's bearer token and account id, refreshed when near expiry.

    Raises `chatgpt_plan.PlanError` when the account is gone or its login has
    lapsed.
    """
    path = _account_path(account_id, user_id)
    with chatgpt_plan._locked(path):
        record = chatgpt_plan._read(path)
        if not record:
            raise chatgpt_plan.PlanError(NO_ACCOUNT if user_id is None else codex_device.CONNECT_NEEDED)
        if float(record["expires_at"]) <= time.time() + 30:
            try:
                record = codex_device.refresh(record)
            except chatgpt_plan.PlanError:
                if user_id is not None:
                    raise chatgpt_plan.PlanError(codex_device.CONNECT_NEEDED) from None
                raise chatgpt_plan.PlanError(
                    f"The shared Codex login of {_account(account_id, record).label} "
                    "has lapsed. A bot admin can renew it with /Codex_Login."
                ) from None
            chatgpt_plan._write(path, record)
        return record["access_token"], record["account_id"]


# --- Usage limits ---


def _quota_key(account_id, user_id):
    return account_id if user_id is None else f"personal:{user_id}:{account_id}"


async def mark_spent(account_id: str, until: Optional[datetime], user_id=None) -> None:
    await SPENT.mark_codex_spent(until, account=_quota_key(account_id, user_id))


async def spent_until(account_id: str, user_id=None) -> Optional[datetime]:
    return await SPENT.codex_spent_until(account=_quota_key(account_id, user_id))


async def active(user_id=None, *, exclude: Iterable[str] = ()) -> Optional[Account]:
    """The account requests use now: the first one not known to be spent."""
    excluded = set(exclude)
    for account in accounts(user_id):
        if account.account_id in excluded:
            continue
        if await spent_until(account.account_id, user_id) is None:
            return account
    return None


async def earliest_reset(user_id=None) -> Optional[datetime]:
    """When the first spent account frees up; None when one is free now."""
    resets = []
    for account in accounts(user_id):
        until = await spent_until(account.account_id, user_id)
        if until is None:
            return None
        resets.append(until)
    return min(resets, default=None)
