"""Exercise the HA cooking-zone actions against a synthetic appliance on a fake transport."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from custom_components import homeconnect_ws
from custom_components.homeconnect_ws.const import DOMAIN
from custom_components.homeconnect_ws.hob_selection import (
    DURATION,
    HEAT,
    JOIN,
    PROGRAM,
    SELECTED,
    ZONE,
)
from homeassistant.const import CONF_DESCRIPTION
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeconnect_websocket.entities import Access, Option, Program
from homeconnect_websocket.errors import CodeResponsError
from pytest_homeassistant_custom_component.common import MockConfigEntry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

POWER = "select_hob_power_program"
STOP = "select_hob_zone_off"
ZONES = {"FrontLeft": 100, "RearLeft": 200, "RearRight": 300, "FrontRight": 400}
OPERATION = "BSH.Common.Status.OperationState"
ACTIVE = "BSH.Common.Root.ActiveProgram"
CONFIRMATION = "Cooking.Common.Event.ConfirmActionAtAppliance"


class SyntheticHob:
    """A model of the reported values, independent of the button or panel UI."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        zone_enum = {code: name for name, code in ZONES.items()} | {120: "Left"}
        options = [
            {"uid": 5122, "name": ZONE, "protocolType": "Integer", "enumeration": zone_enum},
            {
                "uid": 5123,
                "name": HEAT,
                "protocolType": "Integer",
                "min": 0,
                "max": 21,
                "enumeration": {0: "Off", 3: "15", 6: "30", 10: "50", 20: "Boost1", 21: "Boost2"},
            },
            {"uid": 548, "name": DURATION, "protocolType": "Integer", "min": 0, "max": 26640},
            {"uid": 5129, "name": JOIN, "protocolType": "Boolean"},
        ]
        for item in options:
            item.update(access="readwrite", available=True)
        program = {
            "uid": 12289,
            "name": PROGRAM,
            "available": True,
            "execution": "selectonly",
            "options": [{"refUID": item["uid"], "access": "readwrite"} for item in options],
        }
        self.transport = AsyncMock()
        self.appliance = SimpleNamespace(
            info={"type": "Hob", "eNumber": "PXY875KW1E/60"},
            entities={},
            entities_uid={},
            options={},
            programs={},
            session=SimpleNamespace(send_sync=self.transport),
        )
        for item in options:
            option = Option(item, self.appliance)
            self.appliance.options[option.name] = option
            self.appliance.entities_uid[option.uid] = option
        self.appliance.programs[PROGRAM] = Program(program, self.appliance)
        self.states = self.appliance.entities
        self.states[SELECTED] = SimpleNamespace(available=True, access=Access.READ_WRITE)
        for name, value in {
            "BSH.Common.Setting.PowerState": "On",
            "BSH.Common.Setting.ChildLock": False,
            "BSH.Common.Status.RemoteControlActive": True,
            OPERATION: "Ready",
            CONFIRMATION: "Off",
            JOIN: False,
            ACTIVE: 0,
            "Cooking.Hob.Status.Zone.120.State": "Off",
        }.items():
            self.set_value(name, value)
        for zone in ZONES.values():
            self.set_zone(zone)
        entry = MockConfigEntry(
            domain=DOMAIN, data={CONF_DESCRIPTION: {"option": options, "program": [program]}}
        )
        entry.add_to_hass(hass)
        self.connection = SimpleNamespace(connected=True)
        entry.runtime_data = SimpleNamespace(appliance=self.appliance, coordinator=self.connection)
        self.device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, "test-hob")}
        )

    def set_value(self, name: str, value: object) -> None:
        self.states[name] = SimpleNamespace(value=value, available=True)

    def set_zone(self, zone: int, heat: str = "Off", timer: int = 0, remaining: int = 0) -> None:
        running = heat != "Off"
        for suffix, value in {
            "State": "Active" if running else "Off",
            "PowerLevel": heat,
            "JoinZone": False,
            "Duration": timer,
            "RemainingProgramTime": remaining,
            "ActiveProgram": 12289 if running else 0,
        }.items():
            self.set_value(f"Cooking.Hob.Status.Zone.{zone}.{suffix}", value)
        if running:
            self.set_value(OPERATION, "Run")
            self.set_value(ACTIVE, 12289)

    async def call(self, action: str, zone: str, **fields: object) -> None:
        await self.hass.services.async_call(
            DOMAIN, action, {"device_id": self.device.id, "zone": zone, **fields}, blocking=True
        )

    def assert_packet(self, zone: int, heat: int, seconds: int) -> None:
        self.transport.assert_awaited_once()
        message = json.loads(self.transport.await_args.args[0].dump())
        assert (message["action"], message["resource"]) == ("POST", "/ro/selectedProgram")
        (payload,) = message["data"]
        assert payload["program"] == 12289
        assert len(payload["options"]) == 4
        wire = {item["uid"]: item["value"] for item in payload["options"]}
        assert wire == {5122: zone, 5123: heat, 548: seconds, 5129: False}
        assert type(wire[548]) is int
        assert wire[5129] is False


@pytest.fixture
async def hob(hass: HomeAssistant) -> SyntheticHob:
    """Use the same service registration and HA device lookup as a dashboard call."""
    await homeconnect_ws.async_setup(hass, {})
    return SyntheticHob(hass)


@pytest.mark.parametrize(("zone", "code"), list(ZONES.items()))
async def test_cold_zone_selection(hob: SyntheticHob, zone: str, code: int) -> None:
    """A stopped zone's retained timer must not carry over to a new request."""
    hob.set_zone(code, timer=300, remaining=247)
    await hob.call(POWER, zone, power_level="15")
    hob.assert_packet(code, 3, 0)


@pytest.mark.parametrize(
    ("action", "zone", "fields", "expected"),
    [
        (POWER, "FrontLeft", {"power_level": "50"}, (100, 10, 247)),
        (POWER, "FrontLeft", {"duration": 180}, (100, 3, 180)),
        (POWER, "RearRight", {"duration": 45}, (300, 6, 45)),
        (POWER, "RearRight", {"power_level": "15"}, (300, 3, 89)),
        (POWER, "RearRight", {"power_level": "15", "duration": 180}, (300, 3, 180)),
        (POWER, "RearRight", {"duration": 0}, (300, 6, 0)),
        (STOP, "FrontLeft", {}, (100, 0, 247)),
        (STOP, "RearRight", {}, (300, 0, 89)),
    ],
)
async def test_adjust_one_of_two_active_zones(
    hob: SyntheticHob, action: str, zone: str, fields: dict, expected: tuple
) -> None:
    """Each packet carries fields from just its target even with two different timers."""
    hob.set_zone(100, "15", 300, 247)
    hob.set_zone(300, "30", 90, 89)
    await hob.call(action, zone, **fields)
    hob.assert_packet(*expected)


@pytest.mark.parametrize(("label", "code"), [("Boost1", 20), ("Boost2", 21)])
async def test_both_boost_levels_respect_live_maximum(
    hob: SyntheticHob, label: str, code: int
) -> None:
    """Selection honors the current range even if the catalog advertises both levels."""
    option = hob.appliance.options[HEAT]
    await option.update({"max": 18})
    with pytest.raises(ServiceValidationError, match="current limits"):
        await hob.call(POWER, "FrontLeft", power_level=label)
    hob.transport.assert_not_awaited()
    await option.update({"max": 21})
    await hob.call(POWER, "FrontLeft", power_level=label, duration=180)
    hob.assert_packet(100, code, 180)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BSH.Common.Setting.PowerState", "Off"),
        ("BSH.Common.Setting.ChildLock", True),
        ("BSH.Common.Status.RemoteControlActive", False),
        (CONFIRMATION, "Present"),
        (JOIN, True),
        ("Cooking.Hob.Status.Zone.100.JoinZone", True),
        ("Cooking.Hob.Status.Zone.120.State", "Active"),
        ("Cooking.Hob.Status.Zone.100.PowerLevel", "Off"),
        ("Cooking.Hob.Status.Zone.100.State", "NotSelectable"),
        ("Cooking.Hob.Status.Zone.100.RemainingProgramTime", None),
        ("Cooking.Hob.Status.Zone.100.RemainingProgramTime", 301),
        ("Cooking.Hob.Status.Zone.100.RemainingProgramTime", 0),
        ("Cooking.Hob.Status.Zone.100.ActiveProgram", 999),
        (OPERATION, "Ready"),
        (ACTIVE, 0),
    ],
)
async def test_uncertain_state_prevents_a_write(
    hob: SyntheticHob, name: str, value: object
) -> None:
    """A pending prompt, combined zone, stale timer or another mode blocks the packet."""
    hob.set_zone(100, "15", 300, 247)
    hob.set_zone(200, "30")
    hob.set_value(name, value)
    with pytest.raises(ServiceValidationError):
        await hob.call(POWER, "FrontLeft", power_level="30")
    hob.transport.assert_not_awaited()


async def test_timer_needs_active_target_and_off_needs_no_settings(hob: SyntheticHob) -> None:
    """A timer-only selection and stop must never start an idle pan."""
    hob.set_zone(100, "15", 300, 247)
    for action, fields in ((STOP, {}), (POWER, {"duration": 120}), (POWER, {})):
        with pytest.raises(ServiceValidationError):
            await hob.call(action, "FrontRight", **fields)
    hob.transport.assert_not_awaited()


@pytest.mark.parametrize("blocked", ["model", "disconnected", "root", "program", "option"])
async def test_appliance_and_program_access(hob: SyntheticHob, blocked: str) -> None:
    """Verify real runtime checks through the registered action."""
    if blocked == "model":
        hob.appliance.info["eNumber"] = "other"
    elif blocked == "disconnected":
        hob.connection.connected = False
    elif blocked == "root":
        hob.states[SELECTED].access = Access.READ
    elif blocked == "program":
        await hob.appliance.programs[PROGRAM].update({"execution": "startonly"})
    else:
        await hob.appliance.options[DURATION].update({"available": False})
    with pytest.raises(ServiceValidationError):
        await hob.call(POWER, "FrontLeft", power_level="15", duration=180)
    hob.transport.assert_not_awaited()


@pytest.mark.parametrize("failure", [TimeoutError(), CodeResponsError(516, "/ro/selectedProgram")])
async def test_busy_and_timeout_each_send_once(hob: SyntheticHob, failure: Exception) -> None:
    """A failed response propagates to HA without a second appliance request."""
    hob.transport.side_effect = failure
    with pytest.raises(HomeAssistantError):
        await hob.call(POWER, "FrontLeft", power_level="15", duration=180)
    hob.assert_packet(100, 3, 180)


async def test_simultaneous_selections_do_not_overlap(hob: SyntheticHob) -> None:
    """Two dashboards sharing a hob cannot race a pending protocol request."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_reply(*_args: object) -> None:
        entered.set()
        await release.wait()

    hob.transport.side_effect = wait_for_reply
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(hob.call(POWER, "FrontLeft", power_level="15", duration=180))
        await entered.wait()
        try:
            with pytest.raises(ServiceValidationError, match="already being sent"):
                await hob.call(POWER, "FrontRight", power_level="50")
        finally:
            release.set()
    hob.assert_packet(100, 3, 180)
