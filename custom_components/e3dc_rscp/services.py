"""Main Service interfaces, acts as proxy for actual execution."""

from datetime import UTC, datetime, time
import logging

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import (
    DeviceEntry,
    DeviceRegistry,
    async_get,
)
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SERVICE_CLEAR_POWER_LIMITS,
    SERVICE_DELETE_EMOBILITY_CARD,
    SERVICE_EXPORT_EMOBILITY_REPORT,
    SERVICE_MANUAL_CHARGE,
    SERVICE_SET_EMOBILITY_VEHICLE,
    SERVICE_SET_POWER_LIMITS,
    SERVICE_SET_POWER_MODE,
    SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT,
    SERVICE_SET_WALLBOX_PRICES,
    SetPowerMode,
)
from .coordinator import E3DCCoordinator
from .emobility import card_device_identifier

_LOGGER = logging.getLogger(__name__)
_device_map: dict[str, E3DCCoordinator] = {}

ATTR_DEVICEID = "device_id"
ATTR_MAX_CHARGE = "max_charge"
ATTR_MAX_DISCHARGE = "max_discharge"
ATTR_CHARGE_AMOUNT = "charge_amount"
ATTR_MAX_CHARGE_CURRENT = "max_charge_current"
ATTR_POWER_MODE = "power_mode"
ATTR_POWER_VALUE = "power_value"
ATTR_NAME = "name"
ATTR_DESCRIPTION = "description"
ATTR_LICENSE_PLATE = "license_plate"
ATTR_COLOR = "color"
ATTR_HORSEPOWER = "horsepower"
ATTR_AVG_CONSUMPTION = "avg_consumption"
ATTR_BATTERY_CAPACITY = "battery_capacity"
ATTR_START = "start"
ATTR_END = "end"
ATTR_FORMAT = "format"
ATTR_PRICE_TYPE = "price_type"
ATTR_PRICES = "prices"

SCHEMA_CLEAR_POWER_LIMITS = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
    }
)

SCHEMA_SET_POWER_LIMITS = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Optional(ATTR_MAX_CHARGE): vol.All(int, vol.Range(min=0)),
        vol.Optional(ATTR_MAX_DISCHARGE): vol.All(int, vol.Range(min=0)),
    }
)

SCHEMA_SET_WALLBOX_MAX_CHARGE_CURRENT = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Optional(ATTR_MAX_CHARGE_CURRENT): vol.All(int, vol.Range(min=0)),
    }
)

SCHEMA_MANUAL_CHARGE = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Optional(ATTR_CHARGE_AMOUNT): vol.All(int, vol.Range(min=0)),
    }
)


SCHEMA_SET_POWER_MODE = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Required(ATTR_POWER_MODE): vol.All(str),
        vol.Optional(ATTR_POWER_VALUE): vol.All(int, vol.Range(min=0)),
    }
)

SCHEMA_DELETE_EMOBILITY_CARD = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
    }
)

SCHEMA_SET_EMOBILITY_VEHICLE = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Optional(ATTR_NAME): str,
        vol.Optional(ATTR_DESCRIPTION): str,
        vol.Optional(ATTR_LICENSE_PLATE): str,
        vol.Optional(ATTR_COLOR): str,
        vol.Optional(ATTR_HORSEPOWER): vol.Any(str, int, float),
        vol.Optional(ATTR_AVG_CONSUMPTION): vol.All(
            vol.Coerce(float), vol.Range(min=0)
        ),
        vol.Optional(ATTR_BATTERY_CAPACITY): vol.All(
            vol.Coerce(float), vol.Range(min=0)
        ),
    }
)

SCHEMA_EXPORT_EMOBILITY_REPORT = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Optional(ATTR_START): str,
        vol.Optional(ATTR_END): str,
        vol.Optional(ATTR_FORMAT, default="pdf"): vol.In(["pdf", "csv"]),
    }
)

SCHEMA_SET_WALLBOX_PRICES = vol.Schema(
    {
        vol.Required(ATTR_DEVICEID): str,
        vol.Required(ATTR_PRICE_TYPE): vol.In(["charge", "discharge"]),
        vol.Required(ATTR_PRICES): [
            vol.Schema(
                {
                    vol.Required("from"): vol.Any(str, int, float),
                    vol.Required("price"): vol.All(vol.Coerce(float), vol.Range(min=0)),
                }
            )
        ],
    }
)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Central hook to register all services, called by component setup."""

    # hass.services.register(DOMAIN, "servicename", lambda, schema)
    async def async_call_set_power_limits(call: ServiceCall) -> None:
        await _async_set_power_limits(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_SET_POWER_LIMITS,
        service_func=async_call_set_power_limits,
        schema=SCHEMA_SET_POWER_LIMITS,
    )

    async def async_call_clear_power_limits(call: ServiceCall) -> None:
        await _async_clear_power_limits(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_CLEAR_POWER_LIMITS,
        service_func=async_call_clear_power_limits,
        schema=SCHEMA_CLEAR_POWER_LIMITS,
    )

    async def async_call_manual_charge(call: ServiceCall) -> None:
        await _async_manual_charge(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_MANUAL_CHARGE,
        service_func=async_call_manual_charge,
        schema=SCHEMA_MANUAL_CHARGE,
    )

    async def async_call_set_wallbox_max_charge_current(call: ServiceCall) -> None:
        await _async_set_wallbox_max_charge_current(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT,
        service_func=async_call_set_wallbox_max_charge_current,
        schema=SCHEMA_SET_WALLBOX_MAX_CHARGE_CURRENT,
    )

    # hass.services.register(DOMAIN, "servicename", lambda, schema)
    async def async_call_set_power_mode(call: ServiceCall) -> None:
        await _async_set_power_mode(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_SET_POWER_MODE,
        service_func=async_call_set_power_mode,
        schema=SCHEMA_SET_POWER_MODE,
    )

    async def async_call_delete_emobility_card(call: ServiceCall) -> None:
        await _async_delete_emobility_card(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_DELETE_EMOBILITY_CARD,
        service_func=async_call_delete_emobility_card,
        schema=SCHEMA_DELETE_EMOBILITY_CARD,
    )

    async def async_call_set_emobility_vehicle(call: ServiceCall) -> None:
        await _async_set_emobility_vehicle(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_SET_EMOBILITY_VEHICLE,
        service_func=async_call_set_emobility_vehicle,
        schema=SCHEMA_SET_EMOBILITY_VEHICLE,
    )

    async def async_call_export_emobility_report(call: ServiceCall):
        return await _async_export_emobility_report(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_EXPORT_EMOBILITY_REPORT,
        service_func=async_call_export_emobility_report,
        schema=SCHEMA_EXPORT_EMOBILITY_REPORT,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def async_call_set_wallbox_prices(call: ServiceCall) -> None:
        await _async_set_wallbox_prices(hass, call)

    hass.services.async_register(
        domain=DOMAIN,
        service=SERVICE_SET_WALLBOX_PRICES,
        service_func=async_call_set_wallbox_prices,
        schema=SCHEMA_SET_WALLBOX_PRICES,
    )


def _resolve_device_id(hass: HomeAssistant, devid: str) -> E3DCCoordinator:
    """Resolve a device ID to its coordinator with caching."""
    if devid in _device_map:
        return _device_map[devid]
    dev_reg: DeviceRegistry = async_get(hass)
    dev: DeviceEntry | None = dev_reg.async_get(devid)
    if dev is None:
        raise HomeAssistantError(
            f"{SERVICE_SET_POWER_LIMITS}: Unkown device ID {devid}."
        )

    identifier: tuple[str, str]
    uid: str | None = None

    # Follow the via device and make it the new device if it is an E3DC
    if dev.via_device_id is not None:
        via_dev = dev_reg.async_get(dev.via_device_id)
        if via_dev is None:
            raise HomeAssistantError(
                f"{SERVICE_SET_POWER_LIMITS}: Invalid via Device ID {devid}."
            )
        if any(identifier[0] == DOMAIN for identifier in via_dev.identifiers):
            dev = via_dev

    for identifier in dev.identifiers:
        domain: str = identifier[0]
        if domain == DOMAIN:
            uid = identifier[1]
            break

    if uid is None:
        raise HomeAssistantError(
            f"{SERVICE_SET_POWER_LIMITS}: Device {devid} is no E3DC."
        )

    coordinator: E3DCCoordinator = hass.data[DOMAIN][uid]
    _device_map[devid] = coordinator
    return coordinator


def _resolve_wallbox_id(hass: HomeAssistant, devid: str) -> int | None:
    """Resolve a device ID to its wallbox ID."""

    # Get the coordinator
    coordinator: E3DCCoordinator = _resolve_device_id(hass, devid)

    # Get the wallbox Index
    dev_reg: DeviceRegistry = async_get(hass)
    dev: DeviceEntry | None = dev_reg.async_get(devid)
    if dev is None:
        raise HomeAssistantError(
            f"{SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT}: Unkown device ID {devid}."
        )
    for wallbox in coordinator.wallboxes:
        if wallbox["key"] == list(dev.identifiers)[0][1]:
            return wallbox["index"]

    raise HomeAssistantError(
        f"{SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT}: Could not find a Wallbox Index for device ID {devid}."
    )


async def _async_set_wallbox_max_charge_current(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Extract service information and relay to coordinator."""

    coordinator: E3DCCoordinator = _resolve_device_id(
        hass, call.data.get(ATTR_DEVICEID)
    )

    wallbox_index: int | None = _resolve_wallbox_id(hass, call.data.get(ATTR_DEVICEID))

    if wallbox_index is None:
        raise ServiceValidationError(
            f"{SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT}: Service needs to be executed for a E3DC Wallbox!"
        )
    max_charge_current: int | None = call.data.get(ATTR_MAX_CHARGE_CURRENT)
    if max_charge_current is None:
        raise ServiceValidationError(
            f"{SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT}: Need to set {ATTR_MAX_CHARGE_CURRENT}"
        )
    await coordinator.async_set_wallbox_max_charge_current(
        current=max_charge_current, wallbox_index=wallbox_index
    )


async def _async_set_power_limits(hass: HomeAssistant, call: ServiceCall) -> None:
    """Extract service information and relay to coordinator."""
    coordinator: E3DCCoordinator = _resolve_device_id(
        hass, call.data.get(ATTR_DEVICEID)
    )
    max_charge: int | None = call.data.get(ATTR_MAX_CHARGE)
    max_discharge: int | None = call.data.get(ATTR_MAX_DISCHARGE)
    if max_charge is None and max_discharge is None:
        raise ServiceValidationError(
            f"{SERVICE_SET_POWER_LIMITS}: Need to set at least one of {ATTR_MAX_CHARGE} or {ATTR_MAX_DISCHARGE}"
        )
    await coordinator.async_set_power_limits(
        max_charge=max_charge, max_discharge=max_discharge
    )


async def _async_clear_power_limits(hass: HomeAssistant, call: ServiceCall) -> None:
    """Extract service information and relay to coordinator."""
    coordinator: E3DCCoordinator = _resolve_device_id(
        hass, call.data.get(ATTR_DEVICEID)
    )
    await coordinator.async_clear_power_limits()


async def _async_manual_charge(hass: HomeAssistant, call: ServiceCall) -> None:
    """Extract service information and relay to coordinator."""
    coordinator: E3DCCoordinator = _resolve_device_id(
        hass, call.data.get(ATTR_DEVICEID)
    )
    charge_amount: int = call.data.get(ATTR_CHARGE_AMOUNT)
    await coordinator.async_manual_charge(charge_amount_wh=charge_amount)


async def _async_set_power_mode(hass: HomeAssistant, call: ServiceCall) -> None:
    """Extract service information and relay to coordinator."""
    coordinator: E3DCCoordinator = _resolve_device_id(
        hass, call.data.get(ATTR_DEVICEID)
    )
    power_mode: str | None = call.data.get(ATTR_POWER_MODE)
    power_value: int | None = call.data.get(ATTR_POWER_VALUE)

    power_mode_enum: SetPowerMode | None = SetPowerMode.get_enum(power_mode)

    if power_mode_enum is None:
        raise ServiceValidationError(
            f"{SERVICE_SET_POWER_MODE}: Need to set at least one mode"
        )
    if (
        power_mode_enum == SetPowerMode.CHARGE
        or power_mode_enum == SetPowerMode.CHARGE_GRID
        or power_mode_enum == SetPowerMode.DISCHARGE
    ) and (power_value is None or power_value <= 0):
        raise ServiceValidationError(
            f"{SERVICE_SET_POWER_MODE}: must be called with a value above zero for {power_mode}."
        )

    if power_mode_enum == SetPowerMode.NORMAL or power_mode_enum == SetPowerMode.IDLE:
        power_value = None

    await coordinator.async_set_power_mode(mode=power_mode_enum, value=power_value)


def _resolve_emobility_target(
    hass: HomeAssistant, devid: str
) -> tuple[E3DCCoordinator, str | None, DeviceEntry]:
    """Resolve an E3DC device to its coordinator and optional card RFID."""
    coordinator = _resolve_device_id(hass, devid)
    if coordinator.emobility_storage_id is None:
        raise ServiceValidationError(
            "E3DC eMobility cloud is not enabled for this entry"
        )
    dev_reg: DeviceRegistry = async_get(hass)
    dev: DeviceEntry | None = dev_reg.async_get(devid)
    if dev is None:
        raise ServiceValidationError(f"Unknown device ID {devid}")
    for identifier in dev.identifiers:
        if identifier[0] != DOMAIN:
            continue
        for card in coordinator.emobility_cards:
            if (
                card_device_identifier(
                    coordinator.emobility_storage_id, str(card["rfid"])
                )
                == identifier[1]
            ):
                return coordinator, str(card["rfid"]), dev
    return coordinator, None, dev


def _resolve_emobility_card(
    hass: HomeAssistant, devid: str
) -> tuple[E3DCCoordinator, str, DeviceEntry]:
    coordinator, rfid, dev = _resolve_emobility_target(hass, devid)
    if rfid is None:
        raise ServiceValidationError(
            "Service must be called for an E3DC eMobility card device"
        )
    return coordinator, rfid, dev


async def _async_delete_emobility_card(hass: HomeAssistant, call: ServiceCall) -> None:
    """Delete an eMobility card and its Home Assistant device/entities."""
    devid = call.data[ATTR_DEVICEID]
    coordinator, rfid, _dev = _resolve_emobility_card(hass, devid)
    await coordinator.async_delete_emobility_card(rfid)
    ent_reg = er.async_get(hass)
    for entry in er.async_entries_for_device(ent_reg, devid):
        ent_reg.async_remove_entity(entry.entity_id)
    dev_reg: DeviceRegistry = async_get(hass)
    dev_reg.async_remove_device(devid)
    _device_map.pop(devid, None)


async def _async_set_emobility_vehicle(hass: HomeAssistant, call: ServiceCall) -> None:
    """Create or update the vehicle assigned to an eMobility card."""
    devid = call.data[ATTR_DEVICEID]
    coordinator, rfid, _dev = _resolve_emobility_card(hass, devid)
    fields: dict[str, object] = {}
    for key in (
        ATTR_NAME,
        ATTR_DESCRIPTION,
        ATTR_LICENSE_PLATE,
        ATTR_COLOR,
        ATTR_HORSEPOWER,
        ATTR_AVG_CONSUMPTION,
        ATTR_BATTERY_CAPACITY,
    ):
        if key in call.data:
            fields[key] = call.data[key]
    await coordinator.async_update_emobility_vehicle(rfid, fields)


def _service_datetime(
    value: str | None, *, end_of_day: bool = False
) -> datetime | None:
    if value is None or value == "":
        return None
    local_tz = dt_util.now().tzinfo
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        parsed_date = dt_util.parse_date(value)
        if parsed_date is not None:
            clock = time(23, 59, 59) if end_of_day else time(0, 0, 0)
            parsed = datetime.combine(parsed_date, clock)
    if parsed is None:
        raise ServiceValidationError(f"Invalid date/time value {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_tz)
    return dt_util.as_utc(parsed)


async def _async_export_emobility_report(hass: HomeAssistant, call: ServiceCall):
    """Export eMobility sessions for a card or the whole storage."""
    devid = call.data[ATTR_DEVICEID]
    coordinator, rfid, _dev = _resolve_emobility_target(hass, devid)
    now = dt_util.now()
    start = _service_datetime(call.data.get(ATTR_START))
    if start is None:
        start = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        ).astimezone(UTC)
    end = _service_datetime(call.data.get(ATTR_END), end_of_day=True)
    if end is None:
        end = now.astimezone(UTC)
    if end < start:
        raise ServiceValidationError("Export end must be after start")
    return await coordinator.async_export_emobility_report(
        rfid=rfid,
        start=start,
        end=end,
        report_format=call.data.get(ATTR_FORMAT, "pdf"),
    )


async def _async_set_wallbox_prices(hass: HomeAssistant, call: ServiceCall) -> None:
    """Set wallbox charge/discharge prices via the eMobility API."""
    devid = call.data[ATTR_DEVICEID]
    coordinator = _resolve_device_id(hass, devid)
    wallbox_index = _resolve_wallbox_id(hass, devid)
    if wallbox_index is None:
        raise ServiceValidationError(
            "Service must be called for an E3DC wallbox device"
        )
    parsed_prices: list[dict[str, object]] = []
    for item in call.data[ATTR_PRICES]:
        from_value = item["from"]
        if isinstance(from_value, (int, float)) and not isinstance(from_value, bool):
            timestamp = int(from_value)
        else:
            parsed = _service_datetime(str(from_value))
            assert parsed is not None
            timestamp = int(parsed.timestamp() * 1000)
        parsed_prices.append({"from": timestamp, "price": float(item["price"])})
    await coordinator.async_set_wallbox_prices(
        wallbox_index, call.data[ATTR_PRICE_TYPE], parsed_prices
    )
