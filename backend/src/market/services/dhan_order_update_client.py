"""Reads the operator's OWN fills from Dhan, and does nothing else.

The fourth Dhan client, and the second that is not market data (after
`dhan_token_client.py`). It exists for one strategy, `nse-dhan-mirror`, which
copies the operator's real NIFTY option fills into a paper portfolio and
measures how far paper lands from real (DHAN_MIRROR_PLAN.md). Decided
2026-11-29.

TWO SURFACES, BOTH READ-ONLY:

    wss://api-order-update.dhan.co   Dhan's Live Order Update stream. After
                                     connecting the client sends ONE message,
                                     the login, and from then on only
                                     receives. No subscribe, no ping, nothing
                                     else is documented and nothing else is
                                     sent from here.

    GET https://api.dhan.co/v2/trades   Today's trade book, and under the same
                                     base the Trade History
                                     (/{from}/{to}/{page}). Read once per
                                     (re)connect, because the stream does not
                                     replay what happened while this process
                                     was not listening. On that exact URL Dhan
                                     documents GET and nothing else.

WHAT IT DELIBERATELY CANNOT REACH. Dhan's order book shares its URL with
order PLACEMENT (`POST /v2/orders`), and its positions endpoint shares its URL
with "Exit All Positions" (`DELETE /v2/positions`, which squares off the whole
account at market). Neither is named here or allowlisted anywhere, and
`tests/test_no_real_orders.py` asserts that this module sends exactly one
message shape and makes exactly one kind of HTTP request (a GET).

Login, per the docs export of 2026-11-25 (read 2026-11-29):

    {"LoginReq": {"MsgCode": 42, "ClientId": "<id>", "Token": "<jwt>"},
     "UserType": "SELF"}

The token travels in that message, never in a URL, and is never logged.
"""
import json
from datetime import date
from typing import Any, AsyncIterator, Dict, List, Tuple

import httpx
from websockets.asyncio.client import connect as ws_connect

from src import config_utils
from src.logging_config import get_logger
from src.market.services import dhan_auth_state

logger = get_logger("market.order_update")

ORDER_UPDATE_URL = "wss://api-order-update.dhan.co"
TRADE_BOOK_URL = "https://api.dhan.co/v2/trades"
LOGIN_MSG_CODE = 42


class OrderUpdateAuthError(Exception):
    """Dhan refused the token. Retrying with the same one will not help."""


class OrderUpdateUnavailable(Exception):
    """The stream or the trade book could not be read just now."""


def credentials() -> Tuple[str, str]:
    """Read live on every use: the token rotates daily (RenewToken)."""
    return (
        config_utils.get_property_value("dhan.client_id", "") or "",
        config_utils.get_property_value("dhan.access_token", "") or "",
    )


def token_fingerprint():
    """A one-way fingerprint of the configured token, never the token itself.

    The stream compares it with the one it logged in with: Dhan keeps this
    socket open after the token it authenticated with is revoked.
    """
    return dhan_auth_state.fingerprint(credentials()[1] or None)


def has_credentials() -> bool:
    client_id, token = credentials()
    return bool(client_id and token)


def login_message(client_id: str, token: str) -> Dict[str, Any]:
    """The ONE message this module ever sends. Asserted by the safety suite."""
    return {
        "LoginReq": {"MsgCode": LOGIN_MSG_CODE, "ClientId": client_id, "Token": token},
        "UserType": "SELF",
    }


async def stream_messages(url: str = ORDER_UPDATE_URL) -> AsyncIterator[Dict[str, Any]]:
    """Connect, log in, then yield every JSON object Dhan pushes.

    Returns when Dhan closes the socket; raises on a connection error. The
    caller owns reconnecting. `url` is a parameter only so the tests can point
    it at a local fake server; production passes nothing.
    """
    client_id, token = credentials()
    if not (client_id and token):
        raise OrderUpdateAuthError("No Dhan client id or access token configured.")
    async with ws_connect(url, ping_interval=None, close_timeout=5, max_size=None, open_timeout=15) as socket:
        await socket.send(json.dumps(login_message(client_id, token)))
        async for raw in socket:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                logger.debug("Order update stream sent a non-JSON frame (%s chars); ignored", len(raw))
                continue
            if isinstance(payload, dict):
                yield payload


def _timeout() -> int:
    return config_utils.get_property_value_int("dhan.http_timeout_seconds", 30)


async def fetch_todays_fills(url: str = TRADE_BOOK_URL) -> List[Dict[str, Any]]:
    """Today's executed trades in the account, one row per exchange trade.

    A GET with headers only. `url` is a parameter for the tests' local fake.
    """
    client_id, token = credentials()
    if not (client_id and token):
        raise OrderUpdateAuthError("No Dhan client id or access token configured.")
    headers = {"access-token": token, "client-id": client_id, "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=_timeout()) as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as error:
        # The type only: an httpx message can carry the request.
        raise OrderUpdateUnavailable(f"Trade book unreachable ({type(error).__name__}).") from error
    body = response.text
    if response.status_code >= 400:
        if dhan_auth_state.is_authentication_failure(response.status_code, body):
            dhan_auth_state.record_refused(token, "/v2/trades", f"HTTP {response.status_code}")
            raise OrderUpdateAuthError(f"Dhan refused the token on the trade book (HTTP {response.status_code}).")
        raise OrderUpdateUnavailable(f"Trade book returned HTTP {response.status_code}.")
    dhan_auth_state.record_accepted(token, "/v2/trades")
    try:
        rows = response.json()
    except ValueError as error:
        raise OrderUpdateUnavailable("Trade book returned something that is not JSON.") from error
    if isinstance(rows, dict):
        rows = rows.get("data") or []
    return [row for row in rows if isinstance(row, dict)]


HISTORY_MAX_PAGES = 50


async def fetch_fills_between(from_date: date, to_date: date, url: str = TRADE_BOOK_URL) -> List[Dict[str, Any]]:
    """Executed trades between two dates, every page, oldest page first.

    Dhan's Trade History: `GET /v2/trades/{from-date}/{to-date}/{page}`, pages
    counted from 0. The same base URL as today's trade book and, like it, GET
    only -- decided 2026-12-07, after the order-update socket sat on a revoked
    token for a week and missed a position opening (DHAN_MIRROR_PLAN.md
    section 12). It is how the mirror rebuilds the operator's position since it
    was switched on, so an exit is never mistaken for a new trade.

    Stops at the first empty page, and at HISTORY_MAX_PAGES so a server that
    never returns an empty page cannot keep this looping.
    """
    rows: List[Dict[str, Any]] = []
    for page in range(HISTORY_MAX_PAGES):
        batch = await fetch_todays_fills(
            f"{url}/{from_date.isoformat()}/{to_date.isoformat()}/{page}"
        )
        if not batch:
            break
        rows.extend(batch)
    return rows
