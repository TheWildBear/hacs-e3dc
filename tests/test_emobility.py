"""Tests for optional E3DC eMobility cloud support."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import config_flow as config_flow_module
from custom_components.e3dc_rscp import sensor as sensor_platform
from custom_components.e3dc_rscp import switch as switch_platform
from custom_components.e3dc_rscp.const import (
    CONF_EMOBILITY_CLOUD,
    CONF_PORTAL_PASSWORD,
    CONF_PORTAL_USERNAME,
    DOMAIN,
)
from custom_components.e3dc_rscp.emobility import (
    CARD_STATUS_BLOCKED,
    EmobilityAuthError,
    EmobilityClient,
    aggregate_card_sessions,
    card_data_key,
    card_device_identifier,
    card_slug,
    is_card_active,
    parse_cards,
    parse_sessions,
)

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
)


def _jwt(payload: dict) -> str:
    def encode(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode(payload)}.sig"


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        text: str | None = None,
        json_data: object | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._text = text
        self._json = json_data
        self.headers = headers or {}
        self.url = "https://example.invalid/"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self) -> str:
        if self._text is not None:
            return self._text
        return json.dumps(self._json)

    async def json(self, content_type=None):
        return self._json


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def _next(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        response = self.responses.pop(0)
        response.url = url
        return response

    def get(self, url: str, **kwargs):
        return self._next("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self._next("POST", url, **kwargs)

    def request(self, method: str, url: str, **kwargs):
        return self._next(method, url, **kwargs)


def _login_responses(now: float) -> list[_FakeResponse]:
    token = _jwt({"userId": 42, "exp": now + 600, "iat": now})
    reauth = _jwt({"userId": 42, "exp": now + 86400, "iat": now})
    saml_xml = (
        '<samlp:Response Destination="https://e3dc.e3dc.com/'
        'auth-saml/service-providers/customer/assert"></samlp:Response>'
    )
    saml = base64.b64encode(saml_xml.encode()).decode()
    location = f"https://my.e3dc.com/login?token={token}&reAuthToken={reauth}"
    return [
        _FakeResponse(
            text=(
                '<script>const kcContext = {"url": {"loginAction": '
                '"https:\\/\\/auth.hagerenergy.com\\/login?x=1"}};</script>'
            )
        ),
        _FakeResponse(
            text=f'const kcContext = {{"samlPost": {{"SAMLResponse": "{saml}"}}}};'
        ),
        _FakeResponse(status=302, headers={"Location": location}),
    ]


def _cards_payload() -> dict:
    return {
        "id": [1, 2],
        "serialno": [491942006461, 491942006461],
        "rfid": ["FB70032D", "52CFB2B6"],
        "name": ["Ladekarte", "Puck"],
        "description": ["", "Familie"],
        "status": ["OK", "NO_AUTH"],
        "createdAt": ["2026-06-03T10:53:19.000Z"] * 2,
        "updatedAt": ["2026-06-03T11:00:14.000Z"] * 2,
    }


def _sessions_payload() -> dict:
    return {
        "id": [1, 2, 3, 4],
        "sessionID": ["s1", "s2", "s3", "s4"],
        "serialno": [491942006461] * 4,
        "wallboxID": ["wb"] * 4,
        "authType": ["RFID", "OCPP", "NONE", "RFID"],
        "authData": ["fb70032d", "FB70032D", "", ""],
        "status": ["FINISHED", "FINISHED_NO_ACTION", "FINISHED", "FINISHED"],
        "startAt": [
            "2026-06-03T10:31:43.000Z",
            "2026-08-07T13:33:53.000Z",
            "2026-09-01T10:00:00.000Z",
            "2026-09-02T10:00:00.000Z",
        ],
        "stopAt": ["2026-06-03T10:52:27.000Z", None, None, None],
        "energyAll": ["1200.00", "200.50", "999.00", "0.00"],
        "energySolar": ["1000.00", "150.25", "500.00", "0.00"],
    }


def test_parse_cards_columnar_response():
    """The columnar cards payload is normalized per card."""
    cards = parse_cards(_cards_payload())

    assert cards == [
        {
            "id": 1,
            "rfid": "FB70032D",
            "name": "Ladekarte",
            "description": "",
            "status": "OK",
            "created_at": "2026-06-03T10:53:19.000Z",
            "updated_at": "2026-06-03T11:00:14.000Z",
        },
        {
            "id": 2,
            "rfid": "52CFB2B6",
            "name": "Puck",
            "description": "Familie",
            "status": "NO_AUTH",
            "created_at": "2026-06-03T10:53:19.000Z",
            "updated_at": "2026-06-03T11:00:14.000Z",
        },
    ]


def test_parse_sessions_and_aggregate_per_card():
    """Sessions are parsed and aggregated per card, ignoring empty auth data."""
    sessions = parse_sessions(_sessions_payload())
    aggregate = aggregate_card_sessions(sessions, fallback_price=0.33)

    assert len(sessions) == 4
    assert set(aggregate) == {"FB70032D"}
    entry = aggregate["FB70032D"]
    # Card sessions include both RFID and OCPP sessions with matching auth data.
    assert entry["energy_all"] == 1400.5
    assert entry["energy_solar"] == 1150.25
    assert entry["sessions"] == 2
    assert entry["cost_total"] == 0.4622
    assert entry["cost_source"] == "energy_dashboard"
    last = entry["last_session"]
    assert last["start_at"] == datetime(2026, 8, 7, 13, 33, 53, tzinfo=UTC)
    assert last["energy_all_wh"] == 200.5
    assert last["cost"] == 0.0662
    assert last["cost_source"] == "energy_dashboard"


def test_card_helpers_and_status():
    """Helper keys and active status detection work for card data."""
    assert card_slug("FB-7003 2D") == "fb-7003-2d"
    assert card_data_key("123", "FB70032D", "energy") == (
        "emobility-123-fb70032d-energy"
    )
    assert card_device_identifier("123", "FB70032D") == "emobility-123-fb70032d"
    assert is_card_active("OK") is True
    assert is_card_active("active") is True
    assert is_card_active("DENIED") is False
    assert is_card_active(None) is False


@pytest.mark.asyncio
async def test_emobility_client_login_cards_and_card_update():
    """The client performs SAML login and authenticated API calls."""
    now = time.time()
    responses = _login_responses(now)
    responses.append(_FakeResponse(json_data=_cards_payload()))
    responses.append(_FakeResponse(status=204, text=""))
    session = _FakeSession(responses)
    client = EmobilityClient(
        None, "user@example.com", "secret", "491942006461", session=session
    )

    await client.async_login()
    cards = await client.async_get_cards()
    await client.async_set_card_status(cards[0], CARD_STATUS_BLOCKED)

    assert client._token is not None
    assert len(cards) == 2
    assert session.calls[0]["method"] == "GET"
    assert session.calls[1]["method"] == "POST"
    assert session.calls[1]["kwargs"]["data"]["username"] == "user@example.com"
    assert session.calls[2]["method"] == "POST"
    assert session.calls[2]["kwargs"]["allow_redirects"] is False
    assert session.calls[3]["method"] == "GET"
    assert session.calls[3]["kwargs"]["headers"]["Authorization"].startswith("Bearer ")
    assert session.calls[4]["method"] == "PUT"
    assert session.calls[4]["url"].endswith("/e-mobility/491942006461/cards/FB70032D")
    assert session.calls[4]["kwargs"]["json"] == {
        "name": "Ladekarte",
        "description": "",
        "status": CARD_STATUS_BLOCKED,
    }


@pytest.mark.asyncio
async def test_emobility_client_rejects_invalid_login():
    """Missing SAML response on login raises an auth error."""
    session = _FakeSession(
        [
            _FakeResponse(text='{"url": {"loginAction": "https://auth/login"}}'),
            _FakeResponse(text="<html>Invalid username or password</html>"),
        ]
    )
    client = EmobilityClient(None, "user@example.com", "wrong", "123", session=session)

    with pytest.raises(EmobilityAuthError):
        await client.async_login()


@pytest.mark.asyncio
async def test_emobility_client_refreshes_token_after_401():
    """A 401 response refreshes the token and retries the request."""
    now = time.time()
    responses = _login_responses(now)
    refresh_token = _jwt({"userId": 42, "exp": now + 600, "iat": now + 1})
    refresh_reauth = _jwt({"userId": 42, "exp": now + 86400, "iat": now + 1})
    responses.extend(
        [
            _FakeResponse(status=401, text='{"errno": 202}'),
            _FakeResponse(
                json_data={"token": refresh_token, "reAuthToken": refresh_reauth}
            ),
            _FakeResponse(json_data=_cards_payload()),
        ]
    )
    session = _FakeSession(responses)
    client = EmobilityClient(None, "u", "p", "123", session=session)

    cards = await client.async_get_cards()

    assert len(cards) == 2
    assert session.calls[-2]["url"].endswith("/auth-saml/re-auth")
    assert session.calls[-1]["method"] == "GET"


@pytest.mark.asyncio
async def test_coordinator_emobility_poll_and_card_update(coordinator):
    """The coordinator stores card states and updates cards via the API."""
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator._emobility_storage_id = "491942006461"
    coordinator._emobility_client = MagicMock()
    coordinator._emobility_client.async_get_cards = AsyncMock(
        return_value=parse_cards(_cards_payload())
    )
    coordinator._emobility_client.async_get_sessions = AsyncMock(
        return_value=parse_sessions(_sessions_payload())
    )
    coordinator._emobility_client.async_get_cars = AsyncMock(return_value=[])
    coordinator._emobility_client.async_update_card = AsyncMock()
    coordinator._async_get_energy_dashboard_price = AsyncMock(
        return_value=(0.33, "energy_dashboard")
    )

    await coordinator._load_and_process_emobility()

    assert coordinator.emobility_enabled is True
    assert len(coordinator.emobility_cards) == 2
    energy_key = card_data_key("491942006461", "FB70032D", "energy")
    cost_key = card_data_key("491942006461", "FB70032D", "cost")
    last_key = card_data_key("491942006461", "FB70032D", "last-session")
    active_key = card_data_key("491942006461", "FB70032D", "active")
    assert coordinator._mydata[active_key] is True
    assert coordinator._mydata[energy_key] == 1400.5
    assert coordinator._mydata[cost_key] == 0.4622
    attrs = coordinator._mydata[f"{energy_key}-attributes"]
    assert attrs["sessions"] == 2
    assert attrs["solar_energy_wh"] == 1150.25
    assert coordinator._mydata[last_key] == datetime(2026, 8, 7, 13, 33, 53, tzinfo=UTC)
    last_attrs = coordinator._mydata[f"{last_key}-attributes"]
    assert last_attrs["energy_all_wh"] == 200.5
    assert last_attrs["cost"] == 0.0662
    assert coordinator._mydata["emobility-status"] == "connected"
    assert coordinator._mydata["emobility-card-count"] == 2
    assert coordinator._mydata["emobility-active-session"] == "No card"
    other_active_key = card_data_key("491942006461", "52CFB2B6", "active")
    assert coordinator._mydata[other_active_key] is False

    await coordinator.async_set_emobility_card_active("FB70032D", False)
    coordinator._emobility_client.async_update_card.assert_awaited_once()
    call = coordinator._emobility_client.async_update_card.await_args
    assert call.args[0]["rfid"] == "FB70032D"
    assert call.kwargs["status"] == CARD_STATUS_BLOCKED
    assert coordinator._mydata[active_key] is False

    await coordinator.async_set_emobility_card_active("FB70032D", True)
    assert coordinator._mydata[active_key] is True


@pytest.mark.asyncio
async def test_coordinator_emobility_rejects_card_update_without_cloud(coordinator):
    """Card writes fail cleanly when the cloud client is not active."""
    coordinator._emobility_client = None
    with pytest.raises(HomeAssistantError, match="not enabled"):
        await coordinator.async_set_emobility_card_active("FB70032D", True)


@pytest.mark.asyncio
async def test_coordinator_emobility_card_error_keeps_state(coordinator):
    """A failed card write keeps the previous local state."""
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator._emobility_storage_id = "491942006461"
    card = parse_cards(_cards_payload())[0]
    coordinator._emobility_cards = [card]
    coordinator._emobility_cards_by_rfid = {card["rfid"]: card}
    active_key = card_data_key("491942006461", card["rfid"], "active")
    coordinator._mydata[active_key] = True
    coordinator._emobility_client = MagicMock()
    coordinator._emobility_client.async_update_card = AsyncMock(
        side_effect=HomeAssistantError("boom")
    )

    with pytest.raises(HomeAssistantError, match="Failed to update eMobility card"):
        await coordinator.async_set_emobility_card_active(card["rfid"], False)
    assert coordinator._mydata[active_key] is True
    assert card["status"] == "OK"


@pytest.mark.asyncio
async def test_coordinator_emobility_poll_error_is_logged(coordinator):
    """Cloud polling errors are logged without failing the coordinator."""
    coordinator._mydata = {"unchanged": True}
    coordinator.data = coordinator._mydata
    coordinator._emobility_storage_id = "491942006461"
    coordinator._emobility_client = MagicMock()
    coordinator._emobility_client.async_get_cards = AsyncMock(
        side_effect=HomeAssistantError("unreachable")
    )
    coordinator._emobility_client.async_get_sessions = AsyncMock(return_value=[])
    coordinator._emobility_client.async_get_cars = AsyncMock(return_value=[])
    coordinator._async_get_energy_dashboard_price = AsyncMock(return_value=(None, None))

    await coordinator._load_and_process_emobility()

    assert coordinator._mydata["unchanged"] is True
    assert coordinator._next_emobility_update > time.time()


def test_emobility_client_requires_credentials_and_serial(coordinator):
    """The cloud client is only created with credentials and serial number."""
    coordinator._emobility_enabled_option = True
    coordinator._emobility_username = ""
    coordinator._emobility_password = ""
    coordinator.proxy.e3dc = SimpleNamespace(serialNumber="491942006461")
    coordinator._setup_emobility_client()
    assert coordinator.emobility_enabled is False

    coordinator._emobility_username = "user"
    coordinator._emobility_password = "pass"
    coordinator._setup_emobility_client()
    assert coordinator.emobility_enabled is True
    assert coordinator.emobility_storage_id == "491942006461"


def test_build_new_emobility_sensors():
    """Card sensors are created once and later cards are added dynamically."""
    coordinator = MagicMock()
    coordinator.emobility_enabled = True
    coordinator.emobility_storage_id = "491942006461"
    cards = parse_cards(_cards_payload())
    coordinator.emobility_cards = cards
    coordinator.emobility_device_info.side_effect = lambda card: MagicMock()

    known: set[str] = set()
    sensors = sensor_platform._build_new_emobility_sensors(
        coordinator, known, "entry-uid"
    )
    assert [s.entity_description.key for s in sensors] == [
        "emobility-491942006461-fb70032d-energy",
        "emobility-491942006461-fb70032d-cost",
        "emobility-491942006461-fb70032d-last-session",
        "emobility-491942006461-fb70032d-vehicle",
        "emobility-491942006461-52cfb2b6-energy",
        "emobility-491942006461-52cfb2b6-cost",
        "emobility-491942006461-52cfb2b6-last-session",
        "emobility-491942006461-52cfb2b6-vehicle",
    ]
    assert sensors[0].entity_description.translation_key == "emobility-card-energy"
    assert sensors[1].entity_description.translation_key == "emobility-card-cost"
    assert (
        sensors[2].entity_description.translation_key == "emobility-card-last-session"
    )
    assert sensors[3].entity_description.translation_key == "emobility-card-vehicle"
    assert sensors[0].unique_id == ("entry-uid_emobility-491942006461-fb70032d-energy")

    assert (
        sensor_platform._build_new_emobility_sensors(coordinator, known, "entry-uid")
        == []
    )
    coordinator.emobility_cards = cards + [
        {"rfid": "AABBCCDD", "name": "Neu", "status": "NO_AUTH"}
    ]
    more = sensor_platform._build_new_emobility_sensors(coordinator, known, "entry-uid")
    assert [s.entity_description.key for s in more] == [
        "emobility-491942006461-aabbccdd-energy",
        "emobility-491942006461-aabbccdd-cost",
        "emobility-491942006461-aabbccdd-last-session",
        "emobility-491942006461-aabbccdd-vehicle",
    ]


@pytest.mark.asyncio
async def test_emobility_switch_setup_and_actions(hass, config_entry, coordinator):
    """Card switches are created and call the coordinator write method."""
    coordinator._capabilities = {}
    coordinator._wallboxes = []
    coordinator._mydata = {
        card_data_key("491942006461", "FB70032D", "active"): True,
    }
    coordinator.data = coordinator._mydata
    coordinator._emobility_enabled_option = True
    coordinator._emobility_client = MagicMock()
    coordinator._emobility_storage_id = "491942006461"
    coordinator._emobility_cards = parse_cards(_cards_payload())[:1]
    coordinator.emobility_device_info = MagicMock(return_value=MagicMock())
    coordinator.async_set_emobility_card_active = AsyncMock()
    hass.data.setdefault(DOMAIN, {})[config_entry.unique_id] = coordinator
    add_entities = MagicMock()

    await switch_platform.async_setup_entry(hass, config_entry, add_entities)

    entities = add_entities.call_args.args[0]
    by_key = {entity.entity_description.key: entity for entity in entities}
    entity = by_key["emobility-491942006461-fb70032d-active"]
    assert entity.entity_description.translation_key == "emobility-card-active"
    assert entity.is_on is True
    await entity.entity_description.async_turn_off_action(coordinator)
    coordinator.async_set_emobility_card_active.assert_awaited_once_with(
        "FB70032D", False
    )
    coordinator.async_set_emobility_card_active.reset_mock()
    await entity.entity_description.async_turn_on_action(coordinator)
    coordinator.async_set_emobility_card_active.assert_awaited_once_with(
        "FB70032D", True
    )


def test_emobility_translations_present():
    """All new eMobility option and entity translations exist."""
    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    for path in files:
        data = json.loads(path.read_text())
        assert "emobility-card-energy" in data["entity"]["sensor"], path
        assert "emobility-card-active" in data["entity"]["switch"], path
        options = data["options"]["step"]["init"]
        assert "emobility_cloud" in options["data"], path
        assert "portal_username" in options["data"], path
        assert "portal_password" in options["data"], path
        assert "error" in data["options"], path


@pytest.mark.asyncio
async def test_options_flow_emobility_validation(hass, config_entry):
    """The options flow validates portal credentials only when enabled."""
    if hass.config_entries.async_get_entry(config_entry.entry_id) is None:
        config_entry.add_to_hass(hass)
    flow = config_flow_module.E3DCOptionsFlowHandler()
    flow.hass = hass
    flow.handler = config_entry.entry_id

    form = await flow.async_step_init()
    schema = form["data_schema"]
    defaults = {
        str(key): key.default() for key in schema.schema if hasattr(key, "default")
    }
    assert defaults[CONF_EMOBILITY_CLOUD] is False

    with patch.object(
        config_flow_module, "async_validate_portal_login", AsyncMock()
    ) as validate:
        result = await flow.async_step_init(
            {
                "create_battery_devices": False,
                "scan_interval": 10,
                CONF_EMOBILITY_CLOUD: True,
                CONF_PORTAL_USERNAME: " user@example.com ",
                CONF_PORTAL_PASSWORD: "secret",
            }
        )
    assert result["type"] == "create_entry"
    validate.assert_awaited_once_with(hass, "user@example.com", "secret")
    assert result["data"][CONF_EMOBILITY_CLOUD] is True
    assert result["data"][CONF_PORTAL_USERNAME] == "user@example.com"

    with patch.object(
        config_flow_module,
        "async_validate_portal_login",
        AsyncMock(side_effect=EmobilityAuthError("bad")),
    ):
        failed = await flow.async_step_init(
            {
                "create_battery_devices": False,
                "scan_interval": 10,
                CONF_EMOBILITY_CLOUD: True,
                CONF_PORTAL_USERNAME: "user",
                CONF_PORTAL_PASSWORD: "wrong",
            }
        )
    assert failed["type"] == "form"
    assert failed["errors"] == {"base": "invalid_auth"}

    with patch.object(
        config_flow_module, "async_validate_portal_login", AsyncMock()
    ) as validate:
        disabled = await flow.async_step_init(
            {
                "create_battery_devices": False,
                "scan_interval": 10,
                CONF_EMOBILITY_CLOUD: False,
                CONF_PORTAL_USERNAME: "",
                CONF_PORTAL_PASSWORD: "",
            }
        )
    assert disabled["type"] == "create_entry"
    validate.assert_not_awaited()
