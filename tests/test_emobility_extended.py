"""Extended tests for eMobility costs, vehicles, management and events."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.e3dc_rscp import coordinator as coordinator_module
from custom_components.e3dc_rscp import event as event_platform
from custom_components.e3dc_rscp import sensor as sensor_platform
from custom_components.e3dc_rscp import services as services_module
from custom_components.e3dc_rscp import text as text_platform
from custom_components.e3dc_rscp.emobility import (
    card_data_key,
    card_device_identifier,
    find_active_sessions,
    normalize_session,
    parse_cards,
    parse_cars,
    parse_sessions,
    parse_wallbox_prices,
    session_cost,
)

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
)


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


def _cars_payload() -> dict:
    return {
        "id": [14405, 14514],
        "rfid": ["FB70032D", "52CFB2B6"],
        "serialno": [491942006461, 491942006461],
        "name": ["ID3", ""],
        "description": ["Familienauto", ""],
        "licensePlate": ["M-AB 123", ""],
        "color": ["Blau", ""],
        "horsepower": ["204", ""],
        "avgConsumption": [16.5, None],
        "batteryCapacity": [77, None],
        "cardId": [None, None],
        "createdAt": ["2026-06-03T10:53:19.000Z"] * 2,
        "updatedAt": ["2026-06-03T11:00:14.000Z"] * 2,
    }


def _sessions_payload(extra_finished: bool = False) -> dict:
    payload = {
        "id": [1, 2],
        "sessionID": ["s1", "s2"],
        "serialno": [491942006461] * 2,
        "wallboxID": ["WBID", "WBID"],
        "authType": ["RFID", "RFID"],
        "authData": ["FB70032D", "FB70032D"],
        "status": ["FINISHED", "FULL"],
        "startAt": [
            "2026-12-01T10:00:00.000Z",
            "2026-12-31T09:00:00.000Z",
        ],
        "stopAt": ["2026-12-01T12:00:00.000Z", None],
        "energyAll": ["10000.00", "5000.00"],
        "energySolar": ["4000.00", "2000.00"],
        "energyDischarged": ["0", "0"],
        "chargeTimeActive": [7200000, 1800000],
        "chargeTimeInactive": [600000, 300000],
        "chargePrice": [None, None],
        "chargePriceTotal": [None, None],
        "dynamic": [False, False],
        "midEnergy": [True, True],
    }
    if extra_finished:
        for key, value in {
            "id": 3,
            "sessionID": "s3",
            "serialno": 491942006461,
            "wallboxID": "WBID",
            "authType": "RFID",
            "authData": "FB70032D",
            "status": "FINISHED",
            "startAt": "2026-12-30T10:00:00.000Z",
            "stopAt": "2026-12-30T11:00:00.000Z",
            "energyAll": "2000.00",
            "energySolar": "1000.00",
            "energyDischarged": "0",
            "chargeTimeActive": 3600000,
            "chargeTimeInactive": 0,
            "chargePrice": None,
            "chargePriceTotal": None,
            "dynamic": False,
            "midEnergy": True,
        }.items():
            payload[key].append(value)
    return payload


def _card_coordinator():
    coordinator = MagicMock()
    coordinator.emobility_enabled = True
    coordinator.emobility_storage_id = "491942006461"
    coordinator.emobility_cards = parse_cards(_cards_payload())
    coordinator.emobility_device_info.side_effect = lambda card: MagicMock()
    coordinator.emobility_currency = "EUR"
    return coordinator


def test_session_cost_priority_and_fallback():
    """Cloud totals and prices take priority over the fallback price."""
    base = {"energyAll": "10000.00"}
    assert session_cost({**base, "chargePriceTotal": "4.20"}, 0.33) == (
        4.2,
        "cloud",
    )
    assert session_cost({**base, "chargePrice": "0.30"}, 0.33) == (3.0, "cloud")
    assert session_cost(base, 0.33) == (3.3, "energy_dashboard")
    assert session_cost(base, None) == (None, None)
    assert session_cost({"energyAll": "0"}, None) == (0.0, None)


def test_parse_cars_and_active_sessions():
    """Vehicle metadata and active session detection are parsed correctly."""
    cars = parse_cars(_cars_payload())
    assert cars[0]["rfid"] == "FB70032D"
    assert cars[0]["license_plate"] == "M-AB 123"
    assert cars[0]["battery_capacity"] == 77
    assert cars[0]["avg_consumption"] == 16.5

    sessions = parse_sessions(_sessions_payload())
    active = find_active_sessions(sessions, 0.33, {"WBID": "Wallbox 0"})
    assert len(active) == 1
    assert active[0]["session_id"] == "s2"
    assert active[0]["active"] is True
    assert active[0]["wallbox"] == "Wallbox 0"
    assert active[0]["energy_all_wh"] == 5000.0
    assert active[0]["cost"] == 1.65

    normalized = normalize_session(sessions[0], 0.33)
    assert normalized["active"] is False
    assert normalized["duration_active_s"] == 7200.0
    assert normalized["cost"] == 3.3


def test_parse_wallbox_prices():
    """Wallbox price columns are normalized."""
    prices = parse_wallbox_prices(
        {
            "id": [1],
            "serialno": [491942006461],
            "wallboxID": [0],
            "from": [1790000000000],
            "to": [None],
            "price": [0.33],
        }
    )
    assert prices == [
        {
            "id": 1,
            "serialno": 491942006461,
            "wallbox_id": 0,
            "from": 1790000000000,
            "to": None,
            "price": 0.33,
            "created_at": None,
            "updated_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_energy_dashboard_price_extraction(coordinator, hass):
    """Static and entity-based Energy Dashboard import prices are read."""
    manager = SimpleNamespace(
        data={
            "energy_sources": [
                {"type": "solar", "stat_energy_from": "sensor.pv"},
                {"type": "grid", "number_energy_price": 0.33},
            ]
        }
    )
    with patch.object(
        coordinator_module,
        "async_get_energy_manager",
        AsyncMock(return_value=manager),
    ):
        assert await coordinator._async_get_energy_dashboard_price() == (
            0.33,
            "energy_dashboard",
        )

    hass.states.async_set("sensor.grid_price", "0.41")
    manager.data = {
        "energy_sources": [
            {
                "type": "grid",
                "number_energy_price": None,
                "entity_energy_price": "sensor.grid_price",
            }
        ]
    }
    with patch.object(
        coordinator_module,
        "async_get_energy_manager",
        AsyncMock(return_value=manager),
    ):
        assert await coordinator._async_get_energy_dashboard_price() == (
            0.41,
            "energy_dashboard",
        )

    manager.data = {"energy_sources": []}
    with patch.object(
        coordinator_module,
        "async_get_energy_manager",
        AsyncMock(return_value=manager),
    ):
        assert await coordinator._async_get_energy_dashboard_price() == (
            None,
            None,
        )


@pytest.mark.asyncio
async def test_coordinator_extended_emobility_flow(coordinator, hass):
    """Cards, vehicles, costs, sessions, events and exports work together."""
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator._emobility_storage_id = "491942006461"
    coordinator._wallboxes = [
        {
            "index": 0,
            "key": "wb",
            "deviceInfo": {"serial_number": "WBID", "name": "Wallbox 0"},
        }
    ]
    coordinator._emobility_client = MagicMock()
    coordinator._emobility_client.async_get_cards = AsyncMock(
        return_value=parse_cards(_cards_payload())
    )
    coordinator._emobility_client.async_get_cars = AsyncMock(
        return_value=parse_cars(_cars_payload())
    )
    coordinator._emobility_client.async_get_sessions = AsyncMock(
        return_value=parse_sessions(_sessions_payload())
    )
    coordinator._emobility_client.async_update_card = AsyncMock()
    coordinator._emobility_client.async_save_vehicle = AsyncMock()
    coordinator._emobility_client.async_delete_card = AsyncMock()
    coordinator._emobility_client.async_set_wallbox_prices = AsyncMock()
    coordinator._emobility_client.async_export_pdf = AsyncMock(
        return_value=b"%PDF-1.4 test"
    )
    coordinator._async_get_energy_dashboard_price = AsyncMock(
        return_value=(0.33, "energy_dashboard")
    )

    await coordinator._load_and_process_emobility()

    # First poll seeds completed sessions and does not emit events.
    assert coordinator.pop_emobility_events() == []
    storage = "491942006461"
    cost_key = card_data_key(storage, "FB70032D", "cost")
    last_key = card_data_key(storage, "FB70032D", "last-session")
    vehicle_key = card_data_key(storage, "FB70032D", "vehicle")
    assert coordinator._mydata[cost_key] == 4.95
    assert coordinator._mydata[last_key] == datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
    assert coordinator._mydata[vehicle_key] == "ID3"
    assert coordinator._mydata[f"{vehicle_key}-attributes"]["license_plate"] == (
        "M-AB 123"
    )
    assert coordinator._mydata["emobility-vehicle-count"] == 2
    assert coordinator._mydata["emobility-active-session"] == "ID3"
    assert (
        coordinator._mydata["emobility-active-session-attributes"]["session_id"] == "s2"
    )

    # New finished session from a later poll emits one event.
    coordinator._emobility_client.async_get_sessions = AsyncMock(
        return_value=parse_sessions(_sessions_payload(extra_finished=True))
    )
    await coordinator._load_and_process_emobility()
    events = coordinator.pop_emobility_events()
    assert len(events) == 1
    assert events[0]["event_type"] == "finished"
    assert events[0]["attributes"]["session_id"] == "s3"
    assert events[0]["attributes"]["card"] == "Ladekarte"
    assert events[0]["attributes"]["vehicle"] == "ID3"
    assert events[0]["attributes"]["energy_all_wh"] == 2000.0
    assert events[0]["attributes"]["cost"] == 0.66

    # Card name/description update preserves status and updates local data.
    await coordinator.async_update_emobility_card(
        "FB70032D", name="Neu", description="Beschreibung"
    )
    call = coordinator._emobility_client.async_update_card.await_args
    assert call.kwargs == {
        "name": "Neu",
        "description": "Beschreibung",
        "status": "OK",
    }
    assert coordinator._mydata[card_data_key(storage, "FB70032D", "name")] == "Neu"
    assert (
        coordinator._mydata[card_data_key(storage, "FB70032D", "description")]
        == "Beschreibung"
    )

    # Vehicle update maps snake_case service fields to the portal payload.
    await coordinator.async_update_emobility_vehicle(
        "FB70032D",
        {
            "name": "Mein ID3",
            "license_plate": "M-CD 456",
            "battery_capacity": 82,
        },
    )
    vehicle_call = coordinator._emobility_client.async_save_vehicle.await_args
    assert vehicle_call.args[0] == "FB70032D"
    assert vehicle_call.args[1] == 14405
    assert vehicle_call.args[2] == {
        "name": "Mein ID3",
        "description": "Familienauto",
        "color": "Blau",
        "horsepower": "204",
        "licensePlate": "M-CD 456",
        "avgConsumption": 16.5,
        "batteryCapacity": 82,
    }
    assert coordinator._mydata[vehicle_key] == "Mein ID3"

    # CSV export writes a report for the selected card.
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = datetime(2027, 1, 1, tzinfo=UTC)
    csv_result = await coordinator.async_export_emobility_report(
        rfid="FB70032D", start=start, end=end, report_format="csv"
    )
    csv_path = Path(csv_result["path"])
    assert csv_path.exists()
    csv_text = csv_path.read_text()
    assert "session_id" in csv_text
    assert "s1" in csv_text
    csv_path.unlink()

    pdf_result = await coordinator.async_export_emobility_report(
        rfid="FB70032D", start=start, end=end, report_format="pdf"
    )
    pdf_path = Path(pdf_result["path"])
    assert pdf_path.read_bytes() == b"%PDF-1.4 test"
    pdf_path.unlink()
    coordinator._emobility_client.async_export_pdf.assert_awaited_once()

    await coordinator.async_set_wallbox_prices(
        0, "charge", [{"from": 1790000000000, "price": 0.33}]
    )
    coordinator._emobility_client.async_set_wallbox_prices.assert_awaited_once_with(
        0, "charge", [{"from": 1790000000000, "price": 0.33}]
    )

    # Delete removes the card and its data; returns the device identifier.
    identifier = await coordinator.async_delete_emobility_card("52CFB2B6")
    coordinator._emobility_client.async_delete_card.assert_awaited_once()
    assert identifier == card_device_identifier(storage, "52CFB2B6")
    assert all(card["rfid"] != "52CFB2B6" for card in coordinator.emobility_cards)
    assert card_data_key(storage, "52CFB2B6", "active") not in coordinator._mydata


def test_hub_sensors_builder():
    """Hub cloud status and active-session sensors are created when enabled."""
    coordinator = MagicMock()
    coordinator.emobility_enabled = True
    coordinator.emobility_currency = "EUR"
    sensors = sensor_platform._build_emobility_hub_sensors(coordinator, "uid")
    assert [s.entity_description.key for s in sensors] == [
        "emobility-last-sync",
        "emobility-status",
        "emobility-card-count",
        "emobility-vehicle-count",
        "emobility-energy-price",
        "emobility-active-session",
    ]
    coordinator.emobility_enabled = False
    assert sensor_platform._build_emobility_hub_sensors(coordinator, "uid") == []


@pytest.mark.asyncio
async def test_text_platform_entities():
    """Card name and description text entities call the coordinator update."""
    coordinator = _card_coordinator()
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator.async_update_emobility_card = AsyncMock()
    known: set[str] = set()
    entities = text_platform._build_new_emobility_texts(coordinator, known, "entry-uid")
    assert [e.entity_description.key for e in entities] == [
        "emobility-491942006461-fb70032d-name",
        "emobility-491942006461-fb70032d-description",
        "emobility-491942006461-52cfb2b6-name",
        "emobility-491942006461-52cfb2b6-description",
    ]
    name_entity = entities[0]
    name_entity.async_write_ha_state = MagicMock()
    coordinator.data[card_data_key("491942006461", "FB70032D", "name")] = "Alt"
    await name_entity.async_set_value("Neu")
    coordinator.async_update_emobility_card.assert_awaited_once_with(
        "FB70032D", name="Neu"
    )
    description_entity = entities[1]
    description_entity.async_write_ha_state = MagicMock()
    await description_entity.async_set_value("Text")
    coordinator.async_update_emobility_card.assert_awaited_with(
        "FB70032D", description="Text"
    )


def test_event_entity_processes_events():
    """Event entity triggers once per queued event and exposes attributes."""
    coordinator = MagicMock()
    coordinator.pop_emobility_events = MagicMock(
        return_value=[
            {
                "event_type": "finished",
                "attributes": {
                    "session_id": "s3",
                    "energy_all_wh": 2000.0,
                    "cost": 0.66,
                },
            }
        ]
    )
    entity = event_platform.E3DCEvent(
        coordinator,
        event_platform.EMOBILITY_EVENT_DESCRIPTION,
        "uid",
        MagicMock(),
    )
    entity.async_write_ha_state = MagicMock()
    entity._process_emobility_events()
    assert entity.state_attributes["event_type"] == "finished"
    assert entity.state_attributes["session_id"] == "s3"
    assert entity.state is not None
    entity.async_write_ha_state.assert_called_once()


@pytest.mark.asyncio
async def test_new_services_are_registered_and_schemas_validate():
    """New eMobility services are registered with expected schemas."""
    hass = MagicMock()
    await services_module.async_setup_services(hass)
    names = {
        call.kwargs["service"] for call in hass.services.async_register.call_args_list
    }
    assert {
        "delete_emobility_card",
        "set_emobility_vehicle",
        "export_emobility_report",
        "set_wallbox_prices",
    }.issubset(names)
    assert services_module.SCHEMA_DELETE_EMOBILITY_CARD({"device_id": "abc"}) == {
        "device_id": "abc"
    }
    with pytest.raises(ServiceValidationError):
        services_module._service_datetime("not-a-date")


def test_extended_translations_present():
    """New sensor, text, event and service translations exist everywhere."""
    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    sensor_keys = [
        "emobility-card-cost",
        "emobility-card-last-session",
        "emobility-card-vehicle",
        "emobility-last-sync",
        "emobility-cloud-status",
        "emobility-card-count",
        "emobility-vehicle-count",
        "emobility-energy-price",
        "emobility-active-session",
    ]
    service_keys = [
        "delete_emobility_card",
        "set_emobility_vehicle",
        "export_emobility_report",
        "set_wallbox_prices",
    ]
    for path in files:
        data = json.loads(path.read_text())
        for key in sensor_keys:
            assert key in data["entity"]["sensor"], (path, key)
        assert "emobility-card-name" in data["entity"]["text"], path
        assert "emobility-card-description" in data["entity"]["text"], path
        assert "emobility-session-finished" in data["entity"]["event"], path
        for key in service_keys:
            assert key in data["services"], (path, key)
