"""E3DC portal eMobility cloud client."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from datetime import UTC, datetime
import json
import logging
import math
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
WALLBOX_PRICE_TYPES = frozenset({"charge", "discharge"})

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


def _optional_float(value: Any) -> float | None:
    """Return a finite float for API numeric fields, otherwise None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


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


def parse_cars(payload: Any) -> list[dict[str, Any]]:
    """Convert the columnar cars response into vehicle dictionaries."""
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

    vehicles: list[dict[str, Any]] = []
    for index in range(len(rfids)):
        vehicles.append(
            {
                "id": column("id", index),
                "rfid": str(column("rfid", index) or "").strip(),
                "serialno": column("serialno", index),
                "name": str(column("name", index) or ""),
                "description": str(column("description", index) or ""),
                "license_plate": str(column("licensePlate", index) or ""),
                "color": str(column("color", index) or ""),
                "horsepower": str(column("horsepower", index) or ""),
                "avg_consumption": column("avgConsumption", index),
                "battery_capacity": column("batteryCapacity", index),
                "card_id": column("cardId", index),
                "created_at": column("createdAt", index),
                "updated_at": column("updatedAt", index),
            }
        )
    return vehicles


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
        "energyDischarged",
        "chargeTimeActive",
        "chargeTimeInactive",
        "chargePrice",
        "chargePriceTotal",
        "dynamic",
        "midEnergy",
    )

    def column(name: str, index: int) -> Any:
        values = payload.get(name)
        if isinstance(values, list) and index < len(values):
            return values[index]
        return None

    return [{name: column(name, index) for name in fields} for index in range(len(ids))]


def session_cost(
    session: dict[str, Any], fallback_price: float | None
) -> tuple[float | None, str | None]:
    """Return the session cost and its source.

    Priority: portal total -> portal per-kWh price -> Energy Dashboard price.
    """
    energy_kwh = _to_float(session.get("energyAll")) / 1000.0
    cloud_total = _optional_float(session.get("chargePriceTotal"))
    if cloud_total is not None and (cloud_total > 0 or energy_kwh <= 0):
        return round(cloud_total, 4), "cloud"

    cloud_price = _optional_float(session.get("chargePrice"))
    if cloud_price is not None and cloud_price > 0:
        return round(cloud_price * energy_kwh, 4), "cloud"

    if fallback_price is not None and fallback_price > 0:
        return round(fallback_price * energy_kwh, 4), "energy_dashboard"

    if energy_kwh <= 0:
        return 0.0, None
    return None, None


def normalize_session(
    session: dict[str, Any], fallback_price: float | None = None
) -> dict[str, Any]:
    """Normalize one raw session for aggregation, attributes and export."""
    cost, cost_source = session_cost(session, fallback_price)
    start_at = parse_iso_datetime(session.get("startAt"))
    stop_at = parse_iso_datetime(session.get("stopAt"))
    return {
        "id": session.get("id"),
        "session_id": str(session.get("sessionID") or ""),
        "wallbox_id": str(session.get("wallboxID") or ""),
        "auth_type": str(session.get("authType") or ""),
        "rfid": str(session.get("authData") or "").strip(),
        "status": str(session.get("status") or ""),
        "start_at": start_at,
        "stop_at": stop_at,
        "active": stop_at is None,
        "energy_all_wh": round(_to_float(session.get("energyAll")), 3),
        "energy_solar_wh": round(_to_float(session.get("energySolar")), 3),
        "cost": cost,
        "cost_source": cost_source,
        "duration_active_s": round(
            _to_float(session.get("chargeTimeActive")) / 1000.0, 2
        ),
        "duration_inactive_s": round(
            _to_float(session.get("chargeTimeInactive")) / 1000.0, 2
        ),
        "dynamic": bool(session.get("dynamic")),
        "mid_energy": bool(session.get("midEnergy")),
    }


def aggregate_card_sessions(
    sessions: list[dict[str, Any]],
    fallback_price: float | None = None,
    wallbox_names: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate charging sessions per RFID card."""
    aggregate: dict[str, dict[str, Any]] = {}
    wallbox_names = wallbox_names or {}
    for raw_session in sessions:
        rfid = str(raw_session.get("authData") or "").strip().upper()
        if not rfid:
            continue
        session = normalize_session(raw_session, fallback_price)
        session["wallbox"] = wallbox_names.get(
            session["wallbox_id"], session["wallbox_id"] or None
        )
        entry = aggregate.setdefault(
            rfid,
            {
                "energy_all": 0.0,
                "energy_solar": 0.0,
                "sessions": 0,
                "cost_total": 0.0,
                "cost_complete": True,
                "cost_sources": set(),
                "last_session": None,
                "last_session_start": None,
            },
        )
        entry["energy_all"] += session["energy_all_wh"]
        entry["energy_solar"] += session["energy_solar_wh"]
        entry["sessions"] += 1
        if session["cost"] is None:
            entry["cost_complete"] = False
        else:
            entry["cost_total"] += session["cost"]
            if session["cost_source"] is not None:
                entry["cost_sources"].add(session["cost_source"])
        start = session["start_at"]
        last_start = entry["last_session_start"]
        if start is not None and (last_start is None or start > last_start):
            entry["last_session_start"] = start
            entry["last_session"] = session
    for entry in aggregate.values():
        sources = entry.pop("cost_sources")
        if not entry.pop("cost_complete"):
            entry["cost_total"] = None
        else:
            entry["cost_total"] = round(entry["cost_total"], 4)
        if len(sources) == 1:
            entry["cost_source"] = next(iter(sources))
        elif len(sources) > 1:
            entry["cost_source"] = "mixed"
        else:
            entry["cost_source"] = None
    return aggregate


def find_active_sessions(
    sessions: list[dict[str, Any]],
    fallback_price: float | None = None,
    wallbox_names: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return normalized sessions that are still active."""
    wallbox_names = wallbox_names or {}
    active: list[dict[str, Any]] = []
    for raw_session in sessions:
        if parse_iso_datetime(raw_session.get("stopAt")) is not None:
            continue
        session = normalize_session(raw_session, fallback_price)
        session["wallbox"] = wallbox_names.get(
            session["wallbox_id"], session["wallbox_id"] or None
        )
        active.append(session)
    active.sort(
        key=lambda item: item["start_at"] or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return active


def parse_wallbox_prices(payload: Any) -> list[dict[str, Any]]:
    """Convert the columnar wallbox prices response into a list."""
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), list):
        return []

    def column(name: str, index: int) -> Any:
        values = payload.get(name)
        if isinstance(values, list) and index < len(values):
            return values[index]
        return None

    prices: list[dict[str, Any]] = []
    for index in range(len(payload["id"])):
        prices.append(
            {
                "id": column("id", index),
                "serialno": column("serialno", index),
                "wallbox_id": column("wallboxID", index),
                "from": column("from", index),
                "to": column("to", index),
                "price": column("price", index),
                "created_at": column("createdAt", index),
                "updated_at": column("updatedAt", index),
            }
        )
    return prices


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

    async def async_get_cars(self) -> list[dict[str, Any]]:
        """Fetch all vehicle records assigned to charging cards."""
        payload = await self._async_request_json(
            "GET", f"/e-mobility/{self.storage_id}/cars"
        )
        return parse_cars(payload)

    async def async_get_sessions(self) -> list[dict[str, Any]]:
        """Fetch all charging sessions."""
        payload = await self._async_request_json(
            "GET",
            f"/e-mobility/{self.storage_id}/charging",
            params={"sort": "-createdAt"},
        )
        return parse_sessions(payload)

    async def async_update_card(
        self,
        card: dict[str, Any],
        *,
        name: str | None = None,
        description: str | None = None,
        status: str | None = None,
    ) -> None:
        """Update name, description and/or status of a charging card."""
        rfid = str(card.get("rfid") or "").strip()
        if not rfid:
            raise EmobilityError("Charging card RFID is missing")
        await self._async_request_json(
            "PUT",
            f"/e-mobility/{self.storage_id}/cards/{quote(rfid, safe='')}",
            json={
                "name": str(card.get("name") or "" if name is None else name),
                "description": str(
                    card.get("description") or ""
                    if description is None
                    else description
                ),
                "status": str(card.get("status") or "" if status is None else status),
            },
        )

    async def async_set_card_status(self, card: dict[str, Any], status: str) -> None:
        """Update the status of a charging card."""
        await self.async_update_card(card, status=status)

    async def async_delete_card(self, card: dict[str, Any]) -> None:
        """Delete a charging card."""
        rfid = str(card.get("rfid") or "").strip()
        if not rfid:
            raise EmobilityError("Charging card RFID is missing")
        await self._async_request_json(
            "DELETE",
            f"/e-mobility/{self.storage_id}/cards/{quote(rfid, safe='')}",
        )

    async def async_save_vehicle(
        self,
        rfid: str,
        vehicle_id: Any,
        payload: dict[str, Any],
    ) -> None:
        """Create or update a vehicle record linked to a charging card."""
        if vehicle_id not in (None, "", 0, "0"):
            await self._async_request_json(
                "PUT",
                f"/e-mobility/{self.storage_id}/cars/{vehicle_id}",
                json=payload,
            )
        else:
            await self._async_request_json(
                "POST",
                f"/e-mobility/{self.storage_id}/cars",
                json={**payload, "rfid": rfid},
            )

    async def async_get_wallbox_prices(
        self, wallbox_index: int, price_type: str
    ) -> list[dict[str, Any]]:
        """Fetch wallbox charge/discharge price periods."""
        if price_type not in WALLBOX_PRICE_TYPES:
            raise EmobilityError(f"Unsupported wallbox price type {price_type}")
        payload = await self._async_request_json(
            "GET",
            f"/wallboxes/{self.storage_id}/{wallbox_index}/prices/{price_type}",
        )
        return parse_wallbox_prices(payload)

    async def async_set_wallbox_prices(
        self,
        wallbox_index: int,
        price_type: str,
        prices: list[dict[str, Any]],
    ) -> None:
        """Replace wallbox charge/discharge price periods."""
        if price_type not in WALLBOX_PRICE_TYPES:
            raise EmobilityError(f"Unsupported wallbox price type {price_type}")
        await self._async_request_json(
            "POST",
            f"/wallboxes/{self.storage_id}/{wallbox_index}/prices/{price_type}",
            json={"prices": prices},
        )

    async def async_export_pdf(
        self,
        start: str,
        end: str,
        rfid: str | None = None,
    ) -> bytes:
        """Export charging sessions as PDF."""
        params = {"from": start, "to": end}
        if rfid:
            params["filter"] = f"authType=RFID,authData={rfid}"
        session = self._http
        path = f"/e-mobility/{self.storage_id}/charging/export/pdf"
        for attempt in range(2):
            await self.async_ensure_token()
            try:
                async with session.post(
                    f"{EMOBILITY_API_URL}{path}",
                    headers={"Authorization": f"Bearer {self._token}"},
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
                ) as response:
                    status = response.status
                    body = await response.read()
            except (aiohttp.ClientError, TimeoutError) as ex:
                raise EmobilityError(f"eMobility PDF export failed: {ex}") from ex
            if status == 401 and attempt == 0:
                await self.async_refresh()
                continue
            if status < 200 or status >= 300:
                raise EmobilityError(f"eMobility PDF export failed with HTTP {status}")
            if body.startswith(b"%PDF"):
                return body
            try:
                return base64.b64decode(body, validate=True)
            except Exception as ex:  # noqa: BLE001
                raise EmobilityError(
                    "eMobility PDF export returned invalid data"
                ) from ex
        raise EmobilityError("eMobility PDF export was unauthorized")


async def async_validate_portal_login(
    hass: HomeAssistant, username: str, password: str
) -> None:
    """Validate E3DC portal credentials by performing a login."""
    client = EmobilityClient(hass, username, password, storage_id="")
    await client.async_login()
