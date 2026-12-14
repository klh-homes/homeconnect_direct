"""Meat probe temperature of ovens that list it only under the cavity."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from custom_components.homeconnect_ws import HCData
from custom_components.homeconnect_ws.entity_descriptions import get_available_entities
from custom_components.homeconnect_ws.number import HCNumber
from custom_components.homeconnect_ws.sensor import HCSensor
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.exceptions import ServiceValidationError
from homeconnect_websocket.entities import (
    Access,
    DeviceDescription,
    EntityDescription,
    OptionDescription,
)
from homeconnect_websocket.message import Action, Message

if TYPE_CHECKING:
    from homeconnect_websocket.testutils import MockApplianceType

CAVITY_PROBE = "Cooking.Oven.Status.Cavity.001.CurrentMeatprobeTemperature"
GENERAL_PROBE = "Cooking.Oven.Status.CurrentMeatprobeTemperature"
KEY = "sensor_oven_cavity_meatprobe_temperature_001"
PLUGGED = "Cooking.Oven.Status.Cavity.001.MeatprobePlugged"
PLUGGED_KEY = "binary_sensor_oven_cavity_meatprobe_plugged_001"


def _status(uid: int, name: str) -> EntityDescription:
    return EntityDescription(
        uid=uid, name=name, protocolType="Float", access=Access.READ, available=True
    )


def _sensors(appliance_type: str, *statuses: EntityDescription) -> DeviceDescription:
    return DeviceDescription(info={"type": appliance_type}, status=list(statuses))


async def test_cavity_meatprobe_gets_a_sensor(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """The probe is only listed under Cavity.001: names and uids from the HR776GMB1 profile."""
    appliance = await mock_homeconnect_appliance(
        description=_sensors("Oven", _status(6086, CAVITY_PROBE))
    )
    sensors = {item.key: item for item in get_available_entities(appliance)["sensor"]}
    assert KEY in sensors
    assert sensors[KEY].entity == CAVITY_PROBE
    assert sensors[KEY].device_class is SensorDeviceClass.TEMPERATURE
    assert sensors[KEY].entity_registry_enabled_default


async def test_general_meatprobe_is_not_doubled(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """An oven that also has the general probe entity keeps only that sensor."""
    appliance = await mock_homeconnect_appliance(
        description=_sensors("Oven", _status(6086, CAVITY_PROBE), _status(4101, GENERAL_PROBE))
    )
    keys = [item.key for item in get_available_entities(appliance)["sensor"]]
    assert KEY not in keys
    assert "sensor_oven_current_meatprobe_temperature" in keys


async def test_oven_without_meatprobe_gets_no_sensor(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """No probe in the profile, no probe sensor."""
    appliance = await mock_homeconnect_appliance(
        description=_sensors(
            "Oven", _status(6090, "Cooking.Oven.Status.Cavity.001.CurrentTemperature")
        )
    )
    keys = [item.key for item in get_available_entities(appliance)["sensor"]]
    assert KEY not in keys


async def test_cavity_meatprobe_plugged_gets_a_sensor(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """The plug state is listed under Cavity.001 as well (HR776GMB1 profile)."""
    appliance = await mock_homeconnect_appliance(
        description=DeviceDescription(
            info={"type": "Oven"},
            status=[
                EntityDescription(
                    uid=6088,
                    name=PLUGGED,
                    protocolType="Boolean",
                    access=Access.READ,
                    available=True,
                )
            ],
        )
    )
    sensors = {item.key: item for item in get_available_entities(appliance)["binary_sensor"]}
    assert PLUGGED_KEY in sensors
    assert sensors[PLUGGED_KEY].entity == PLUGGED
    assert sensors[PLUGGED_KEY].device_class is BinarySensorDeviceClass.PLUG


async def test_target_temperature_comes_from_the_status(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """The target is the cavity status, only listed while cooking (HR776GMB1)."""
    name = "Cooking.Oven.Status.Server.Cavity.001.MeatProbeSetpointTemperatureCelsius"
    appliance = await mock_homeconnect_appliance(
        description=_sensors(
            "Oven",
            _status(2071, name),
            _status(6084, "Cooking.Oven.Status.Cavity.001.CurrentTemperature"),
        )
    )
    sensors = {item.key: item for item in get_available_entities(appliance)["sensor"]}
    description = sensors["sensor_oven_meatprobe_target_temperature_001"]
    assert description.entity == name
    assert description.device_class is SensorDeviceClass.TEMPERATURE
    assert description.entity_registry_enabled_default


PROBE_V2_ENUM = {"0": "Off", **{str(t): f"{t}dC" for t in range(30, 100)}}
PROBE_V2_STATUS = "Cooking.Oven.Status.Cavity.001.MeatProbeTemperatureV2"
PROBE_V2_OPTION = "Cooking.Oven.Option.MeatProbeTemperatureV2"


async def test_target_temperature_prefers_v2_status_over_server_status(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """MeatProbeTemperatureV2 status stays available and maps Off->None, 53dC->53."""
    server_name = "Cooking.Oven.Status.Server.Cavity.001.MeatProbeSetpointTemperatureCelsius"
    appliance = await mock_homeconnect_appliance(
        description=DeviceDescription(
            info={"type": "Oven", "deviceID": "oven_1"},
            status=[
                _status(2071, server_name),
                EntityDescription(
                    uid=6325,
                    name=PROBE_V2_STATUS,
                    protocolType="Integer",
                    access=Access.READ,
                    available=True,
                    enumeration=PROBE_V2_ENUM,
                ),
                _status(6084, "Cooking.Oven.Status.Cavity.001.CurrentTemperature"),
            ],
        )
    )
    available = get_available_entities(appliance)
    sensors = {item.key: item for item in available["sensor"]}
    description = sensors["sensor_oven_meatprobe_target_temperature_001"]
    assert description.entity == PROBE_V2_STATUS
    assert description.device_class is SensorDeviceClass.TEMPERATURE

    runtime_data = HCData(
        appliance=appliance,
        device_info=MagicMock(),
        available_entity_descriptions=available,
        coordinator=MagicMock(connected=True),
    )
    sensor = HCSensor(description, runtime_data)
    assert sensor.options is None

    await appliance.entities[PROBE_V2_STATUS].update({"value": 0})
    assert sensor.native_value is None

    await appliance.entities[PROBE_V2_STATUS].update({"value": 53})
    assert sensor.native_value == 53


async def test_meatprobe_v2_option_reads_and_writes_raw_temperature(
    mock_homeconnect_appliance: MockApplianceType,
) -> None:
    """MeatProbeTemperatureV2 option exposes a writable number entity."""
    appliance = await mock_homeconnect_appliance(
        description=DeviceDescription(
            info={"type": "Oven", "deviceID": "oven_1"},
            option=[
                OptionDescription(
                    uid=5144,
                    name=PROBE_V2_OPTION,
                    protocolType="Integer",
                    access=Access.READ_WRITE,
                    available=True,
                    min=0,
                    max=99,
                    enumeration=PROBE_V2_ENUM,
                )
            ],
        )
    )
    available = get_available_entities(appliance)
    numbers = {item.key: item for item in available["number"]}
    description = numbers["number_oven_meatprobe_temperature"]
    assert description.entity == PROBE_V2_OPTION
    assert description.device_class is NumberDeviceClass.TEMPERATURE

    runtime_data = HCData(
        appliance=appliance,
        device_info=MagicMock(),
        available_entity_descriptions=available,
        coordinator=MagicMock(connected=True),
    )
    number = HCNumber(description, runtime_data)
    await appliance.entities[PROBE_V2_OPTION].update({"value": 53})
    assert number.native_value == 53

    await appliance.entities[PROBE_V2_OPTION].update({"value": 0})
    assert number.native_value == 0

    await number.async_set_native_value(59)
    appliance.session.send_sync.assert_awaited_once_with(
        Message(resource="/ro/values", action=Action.POST, data={"uid": 5144, "value": 59})
    )

    appliance.session.send_sync.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await number.async_set_native_value(15)
    assert err.value.translation_key == "invalid_enum_number"
    assert err.value.translation_placeholders == {
        "value": "15",
        "allowed": "0, 30-99",
        "unit": "°C",
    }
    appliance.session.send_sync.assert_not_awaited()
