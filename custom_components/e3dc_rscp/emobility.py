"""E3DC portal eMobility cloud client."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from datetime import UTC, datetime
import json
import logging
import re
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

PORTAL_LOGIN_URL = (
    "https://e3dc.e3dc.com/auth-saml/service-providers/customer/login?app=e3dc"
)
PORTAL_REAUTH_URL = "https://e3dc.e3dc.com/auth-saml/re-auth"
PORTAL_ASSERT_URL = "https://e3dc.e3dc.com/auth-saml/service-providers/customer/assert"
EMOBILITY_API_URL = "https://e-mobility.e3dc.com"

CARD_STATUS_ACTIVE = "OK"
CARD_STATUS_BLOCKED = "DENIED"
CARD_ACTIVE_STATUSES = frozenset({"OK", "ACTIVE"})
CARD_STATUS_INACTIVE = frozenset(
    {"NO_AUTH", "DENIED", "REJECTED", "INACTIVE", "EXPIRED"}
)

_TOKEN_REFRESH_MARGIN = 60
_REQUEST_TIMEOUT = 30


class EmobilityError(HomeAssistantError):
    """Raised when an eMobility API request fails."""


class EmobilityAuthError(EmobilityError):
    """Raised when portal authentication fails."""


def _jwt_payload(token: str) -> dict[str, Any]:
    """Decode the payload of a JWT without validating its signature."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, TypeError, json.JSONDecodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _jwt_exp(token: str) -> float | None:
    exp = _jwt_payload(token).get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return float(exp)


def card_slug(rfid: str) -> str:
    """Return a stable kebab-case identifier fragment for a card RFID."""
    return re.sub(r"[^a-z0-9]+", "-", str(rfid).lower()).strip("-")


def card_data_key(storage_id: str, rfid: str, suffix: str) -> str:
    """Return the coordinator data key for a per-card eMobility entity."""
    return f"emobility-{storage_id}-{card_slug(rfid)}-{suffix}"


def card_device_identifier(storage_id: str, rfid: str) -> str:
    """Return the stable device identifier for an eMobility card."""
    return f"emobility-{storage_id}-{card_slug(rfid)}"


def is_card_active(status: Any) -> bool:
    """Return True when the portal reports the card as active."""
    return str(status or "").upper() in CARD_ACTIVE_STATUSES


def _to_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_iso_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp from the portal API."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def parse_cards(payload: Any) -> list[dict[str, Any]]:
    """Convert the columnar cards response into a list of card dictionaries."""
    if not isinstance(payload, dict):
        return []
    rfids = payload.get("rfid")
    if not isinstance(rfids, list):
        return []

    def column(name: str, index: int) -> Any:
        values = payload.get(name)
        if isinstance(values, list) and index < len(values):
            return values[index]
        return None

    cards: list[dict[str, Any]] = []
    for index, raw_rfid in enumerate(rfids):
        rfid = str(raw_rfid or "").strip()
        if not rfid:
            continue
        cards.append(
            {
                "id": column("id", index),
                "rfid": rfid,
                "name": str(column("name", index) or ""),
                "description": str(column("description", index) or ""),
                "status": str(column("status", index) or "").upper(),
                "created_at": column("createdAt", index),
                "updated_at": column("updatedAt", index),
            }
        )
    return cards


def parse_sessions(payload: Any) -> list[dict[str, Any]]:
    """Convert the columnar charging response into session dictionaries."""
    if not isinstance(payload, dict):
        return []
    ids = payload.get("id")
    if not isinstance(ids, list):
        return []

    fields = (
        "id",
        "sessionID",
        "serialno",
        "wallboxID",
        "authType",
        "authData",
        "status",
        "startAt",
        "stopAt",
        "energyAll",
        "energySolar",
    )

    def column(name: str, index: int) -> Any:
        values = payload.get(name)
        if isinstance(values, list) and index < len(values):
            return values[index]
        return None

    return [{name: column(name, index) for name in fields} for index in range(len(ids))]


def aggregate_card_sessions(
    sessions: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Aggregate charging sessions per RFID card."""
    aggregate: dict[str, dict[str, Any]] = {}
    for session in sessions:
        rfid = str(session.get("authData") or "").strip().upper()
        if not rfid:
            continue
        entry = aggregate.setdefault(
            rfid,
            {
                "energy_all": 0.0,
                "energy_solar": 0.0,
                "sessions": 0,
                "last_session": None,
                "last_session_energy": 0.0,
            },
        )
        energy = _to_float(session.get("energyAll"))
        entry["energy_all"] += energy
        entry["energy_solar"] += _to_float(session.get("energySolar"))
        entry["sessions"] += 1
        start = parse_iso_datetime(session.get("startAt"))
        last_session = entry["last_session"]
        if start is not None and (last_session is None or start > last_session):
            entry["last_session"] = start
            entry["last_session_energy"] = energy
    return aggregate


def _clear_portal_cookies(session: aiohttp.ClientSession) -> None:
    """Remove stale E3DC portal auth cookies before starting a SAML login.

    The shared Home Assistant client session can already hold cookies from a
    previous login (for example the options-flow credential check). With those
    cookies the SAML provider may skip the login form, so a fresh login must
    clear only the E3DC/Hager auth domains first.
    """
    jar = getattr(session, "cookie_jar", None)
    if jar is None:
        return
    domains: set[str] = set()
    try:
        cookies = list(jar)
    except TypeError:
        return
    for cookie in cookies:
        domain = str(cookie.get("domain") or "")
        if domain.endswith("e3dc.com") or domain.endswith("hagerenergy.com"):
            domains.add(domain)
    for domain in domains:
        with contextlib.suppress(KeyError, AttributeError):
            jar.clear_domain(domain)


class EmobilityClient:
    """Async client for the E3DC portal eMobility API."""

    def __init__(
        self,
        hass: HomeAssistant | None,
        username: str,
        password: str,
        storage_id: str,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Initialize the eMobility client."""
        self._hass = hass
        self.username = username
        self.password = password
        self.storage_id = str(storage_id)
        self._session = session
        self._token: str | None = None
        self._reauth_token: str | None = None
        self._token_exp: float | None = None
        self._auth_lock = asyncio.Lock()

    @property
    def _http(self) -> aiohttp.ClientSession:
        if self._session is not None:
            return self._session
        assert self._hass is not None
        return async_get_clientsession(self._hass)

    async def async_login(self) -> None:
        """Log in to the E3DC portal using the SAML flow."""
        async with self._auth_lock:
            await self._async_login_locked()

    async def _async_login_locked(self) -> None:
        session = self._http
        _clear_portal_cookies(session)
        try:
            async with session.get(
                PORTAL_LOGIN_URL, timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT)
            ) as start_response:
                if start_response.status >= 400:
                    raise EmobilityAuthError(
                        f"E3DC portal login page returned HTTP {start_response.status}"
                    )
                start_html = await start_response.text()
                start_url = str(start_response.url)

            login_match = re.search(r'"loginAction"\s*:\s*"([^"]+)"', start_html)
            if login_match is None:
                raise EmobilityAuthError("E3DC portal login page could not be parsed")
            login_action = (
                login_match.group(1).replace("\\/", "/").replace("\\u0026", "&")
            )

            async with session.post(
                login_action,
                data={
                    "username": self.username,
                    "password": self.password,
                    "credentialId": "",
                },
                headers={
                    "Referer": start_url,
                    "Origin": "https://auth.hagerenergy.com",
                },
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
            ) as login_response:
                login_html = await login_response.text()
                saml_match = re.search(r'"SAMLResponse":\s*"([^"]+)"', login_html)
                if saml_match is None:
                    raise EmobilityAuthError(
                        "E3DC portal login failed: invalid credentials or additional "
                        "verification is required"
                    )
                saml_response = saml_match.group(1)
                try:
                    saml_xml = base64.b64decode(saml_response).decode("utf-8", "ignore")
                    dest_match = re.search(r'Destination="([^"]+)"', saml_xml)
                except Exception:  # noqa: BLE001 - fallback to known endpoint
                    dest_match = None

            destination = (
                dest_match.group(1) if dest_match is not None else PORTAL_ASSERT_URL
            )
            if not destination.startswith("https://e3dc.e3dc.com/"):
                destination = PORTAL_ASSERT_URL

            async with session.post(
                destination,
                data={"SAMLResponse": saml_response},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
            ) as assert_response:
                location = assert_response.headers.get("Location", "")
                if assert_response.status not in (301, 302, 303, 307, 308):
                    raise EmobilityAuthError(
                        "E3DC portal login failed while completing SAML login"
                    )

            params = parse_qs(urlparse(location).query)
            token = params.get("token", [None])[0]
            reauth_token = params.get("reAuthToken", [None])[0]
            if not token or not reauth_token:
                raise EmobilityAuthError("E3DC portal login returned no tokens")
        except EmobilityError:
            raise
        except (aiohttp.ClientError, TimeoutError) as ex:
            raise EmobilityError("E3DC portal is not reachable") from ex

        self._set_tokens(token, reauth_token)

    def _set_tokens(self, token: str, reauth_token: str) -> None:
        self._token = token
        self._reauth_token = reauth_token
        self._token_exp = _jwt_exp(token)
        _LOGGER.debug(
            "E3DC portal login succeeded (token expires at %s)", self._token_exp
        )

    async def _async_refresh_locked(self) -> None:
        session = self._http
        if self._reauth_token:
            try:
                async with session.post(
                    PORTAL_REAUTH_URL,
                    data={"reAuthToken": self._reauth_token},
                    timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
                ) as response:
                    if response.status == 200:
                        data = await response.json(content_type=None)
                        if isinstance(data, dict):
                            token = data.get("token")
                            reauth_token = data.get("reAuthToken")
                            if isinstance(token, str) and isinstance(reauth_token, str):
                                self._set_tokens(token, reauth_token)
                                return
            except (aiohttp.ClientError, TimeoutError, ValueError):
                _LOGGER.debug("E3DC portal re-auth failed, doing full login")
        await self._async_login_locked()

    async def async_refresh(self) -> None:
        """Refresh the auth token, falling back to a full portal login."""
        async with self._auth_lock:
            await self._async_refresh_locked()

    async def async_ensure_token(self) -> None:
        """Ensure a valid auth token is available."""
        async with self._auth_lock:
            now = time.time()
            if (
                self._token
                and self._token_exp is not None
                and self._token_exp - _TOKEN_REFRESH_MARGIN > now
            ):
                return
            await self._async_refresh_locked()

    async def _async_request_json(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        session = self._http
        request_kwargs = dict(kwargs)
        request_kwargs.setdefault(
            "timeout", aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT)
        )

        for attempt in range(2):
            await self.async_ensure_token()
            request_headers = dict(headers or {})
            request_headers["Authorization"] = f"Bearer {self._token}"
            try:
                async with session.request(
                    method,
                    f"{EMOBILITY_API_URL}{path}",
                    headers=request_headers,
                    **request_kwargs,
                ) as response:
                    status = response.status
                    text = await response.text()
                    content_type = response.headers.get("Content-Type", "")
            except (aiohttp.ClientError, TimeoutError) as ex:
                raise EmobilityError(
                    f"eMobility API request {method} {path} failed: {ex}"
                ) from ex

            if status == 401 and attempt == 0:
                await self.async_refresh()
                continue
            if status < 200 or status >= 300:
                raise EmobilityError(
                    f"eMobility API request {method} {path} failed with HTTP {status}"
                )
            if status == 204 or not text:
                return None
            try:
                return json.loads(text)
            except ValueError as ex:
                raise EmobilityError(
                    f"eMobility API returned invalid JSON for {method} {path} "
                    f"({content_type})"
                ) from ex

        raise EmobilityError(f"eMobility API request {method} {path} was unauthorized")

    async def async_get_cards(self) -> list[dict[str, Any]]:
        """Fetch all charging cards."""
        payload = await self._async_request_json(
            "GET", f"/e-mobility/{self.storage_id}/cards"
        )
        return parse_cards(payload)

    async def async_get_sessions(self) -> list[dict[str, Any]]:
        """Fetch all charging sessions."""
        payload = await self._async_request_json(
            "GET",
            f"/e-mobility/{self.storage_id}/charging",
            params={"sort": "-createdAt"},
        )
        return parse_sessions(payload)

    async def async_set_card_status(self, card: dict[str, Any], status: str) -> None:
        """Update the status of a charging card."""
        rfid = str(card.get("rfid") or "").strip()
        if not rfid:
            raise EmobilityError("Charging card RFID is missing")
        await self._async_request_json(
            "PUT",
            f"/e-mobility/{self.storage_id}/cards/{quote(rfid, safe='')}",
            json={
                "name": str(card.get("name") or ""),
                "description": str(card.get("description") or ""),
                "status": status,
            },
        )


async def async_validate_portal_login(
    hass: HomeAssistant, username: str, password: str
) -> None:
    """Validate E3DC portal credentials by performing a login."""
    client = EmobilityClient(hass, username, password, storage_id="")
    await client.async_login()
