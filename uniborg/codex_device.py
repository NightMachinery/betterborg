"""Codex device authorization over HTTPS.

A login links one Telegram user's personal ChatGPT plan, or, for an admin,
adds an account to the shared Codex pool (`codex_pool`).
"""

import asyncio
from dataclasses import dataclass
import time

import httpx

from codexsub import auth as _auth
from uniborg import chatgpt_plan


#: The device login itself (endpoints, the Codex client id, claims, token
#: records and refresh) is codexsub's; this module adds the Telegram flows.
ISSUER = _auth.ISSUER
CLIENT_ID = _auth.CLIENT_ID
DEVICE_URL = _auth.DEVICE_URL
DEVICE_API = _auth.DEVICE_API
TOKEN_URL = _auth.TOKEN_URL
BACKEND_URL = _auth.BACKEND_URL
AUTH_CLAIM = _auth.AUTH_CLAIM
LOGIN_TIMEOUT = _auth.LOGIN_TIMEOUT
CONNECT_NEEDED = "Reconnect your ChatGPT account with /Codex_Login in my private chat."
USER_CODE = _auth.USER_CODE

_value = _auth._value
_response = _auth._response
AccountClaims = _auth.AccountClaims
_record = _auth.token_record


@dataclass(frozen=True, repr=False)
class DeviceLogin:
    user_id: int
    user_code: str
    device_auth_id: str
    interval: int
    previous: dict
    deadline: float
    #: Adds the account to the shared Codex pool instead of linking a plan.
    pool: bool = False


async def start(user_id, *, pool=False):
    if not pool:
        from uniborg import codex_pool

        await asyncio.to_thread(codex_pool._migrate, user_id)
    previous = (
        None
        if pool
        else await asyncio.to_thread(chatgpt_plan._read, chatgpt_plan._path(user_id))
    )
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            response = await client.post(f"{DEVICE_API}/usercode", json={"client_id": CLIENT_ID})
        except httpx.HTTPError:
            raise chatgpt_plan.PlanError("OpenAI sign-in is temporarily unavailable.") from None
    data = _response(response)
    code = _value(data, "user_code" if "user_code" in data else "usercode", limit=24)
    try:
        interval = int(data.get("interval", 5))
    except (TypeError, ValueError):
        interval = 5
    if not USER_CODE.fullmatch(code) or not 0 <= interval <= 60:
        raise chatgpt_plan.PlanError("OpenAI returned an invalid Codex sign-in code.")
    return DeviceLogin(
        user_id, code, _value(data, "device_auth_id", limit=1024), max(2, interval),
        chatgpt_plan._connection_identity(previous), time.monotonic() + LOGIN_TIMEOUT,
        pool,
    )


async def complete(login):
    remaining = max(0, login.deadline - time.monotonic())
    try:
        async with asyncio.timeout(remaining), httpx.AsyncClient(timeout=15) as client:
            while True:
                response = await client.post(f"{DEVICE_API}/token", json={
                    "device_auth_id": login.device_auth_id, "user_code": login.user_code,
                })
                if response.status_code in (403, 404):
                    await asyncio.sleep(login.interval)
                    continue
                grant = _response(response)
                break
            payload = _response(await client.post(TOKEN_URL, data={
                "grant_type": "authorization_code", "client_id": CLIENT_ID,
                "redirect_uri": f"{ISSUER}/deviceauth/callback",
                "code": _value(grant, "authorization_code"),
                "code_verifier": _value(grant, "code_verifier"),
            }))
    except TimeoutError:
        raise chatgpt_plan.PlanError("The Codex sign-in code expired. Send /Codex_Login to try again.") from None
    except httpx.HTTPError:
        raise chatgpt_plan.PlanError("OpenAI sign-in is temporarily unavailable.") from None
    save = asyncio.create_task(asyncio.to_thread(_save, login, payload))
    try:
        return await asyncio.shield(save)
    except asyncio.CancelledError:
        # Wait for the interprocess write before a caller unlinks the record.
        await asyncio.gather(save, return_exceptions=True)
        raise


def verified_claims(payload) -> AccountClaims:
    return _auth.verified_claims(payload)


def _verified_account(payload):
    claims = verified_claims(payload)
    return claims.subject, claims.account_id


def _save(login, payload):
    from uniborg import codex_pool

    return codex_pool.add(
        owner_id=login.user_id, payload=payload,
        user_id=None if login.pool else login.user_id,
        previous_login=login.previous,
    )


def refresh(record):
    return _auth.refresh(record, connect_needed=CONNECT_NEEDED, verify=verified_claims)
