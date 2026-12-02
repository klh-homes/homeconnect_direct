"""Select a single cooking zone's settings through the paired Bosch hob."""

from __future__ import annotations

import math
from functools import partial
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.const import CONF_DESCRIPTION
from homeassistant.exceptions import ServiceValidationError
from homeconnect_websocket.entities import Access
from homeconnect_websocket.errors import CodeResponsError

from .const import DOMAIN
from .helpers import encode_program_options, error_decorator, get_config_entry_from_call

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall
    from homeconnect_websocket import HomeAppliance
    from homeconnect_websocket.entities import Program

PROGRAM = "Cooking.Hob.Program.PowerLevelMode"
SELECTED = "BSH.Common.Root.SelectedProgram"
ZONE = "Cooking.Hob.Option.ZoneSelector"
HEAT = "Cooking.Hob.Option.PowerLevel"
DURATION = "BSH.Common.Option.Duration"
JOIN = "Cooking.Hob.Option.JoinZone"
ZONE_STATUS = "Cooking.Hob.Status.Zone."
ZONES = {"FrontLeft": 100, "RearLeft": 200, "RearRight": 300, "FrontRight": 400}
WRITABLE = (Access.READ_WRITE, Access.WRITE_ONLY)


def _live_value(appliance: HomeAppliance, name: str) -> object:
    """Read an available value reported by the appliance."""
    entity = appliance.entities.get(name)
    if entity is None or getattr(entity, "available", True) is not True or entity.value is None:
        msg = f"The hob is not reporting {name}"
        raise ServiceValidationError(msg)
    return entity.value


def _power_program(appliance: HomeAppliance) -> Program:
    """Check the panel, program and live write permissions before any selection."""
    if appliance.info.get("eNumber") != "PXY875KW1E/60" or appliance.info.get("type") != "Hob":
        msg = "Zone selection currently supports the Bosch PXY875KW1E/60"
        raise ServiceValidationError(msg)
    for name, required in (
        ("BSH.Common.Setting.PowerState", "On"),
        ("BSH.Common.Setting.ChildLock", False),
        ("BSH.Common.Status.RemoteControlActive", True),
        ("Cooking.Common.Event.ConfirmActionAtAppliance", "Off"),
        (JOIN, False),
    ):
        if _live_value(appliance, name) != required:
            msg = f"Selection requires {name} = {required}"
            raise ServiceValidationError(msg)
    program = appliance.programs.get(PROGRAM)
    if (
        program is None
        or not program.available
        or program.execution
        not in (
            "selectonly",
            "selectandstart",
        )
    ):
        msg = "The hob power program is not selectable"
        raise ServiceValidationError(msg)
    root = appliance.entities.get(SELECTED)
    if root is None or not root.available or root.access not in WRITABLE:
        msg = "The hob is not accepting program selections"
        raise ServiceValidationError(msg)
    for name in (ZONE, HEAT, DURATION, JOIN):
        option = appliance.options.get(name)
        if option is None or not option.available or option.access not in WRITABLE:
            msg = f"The hob is not accepting {name}"
            raise ServiceValidationError(msg)
    return program


def _zone_heat(appliance: HomeAppliance, zone: str, program: Program) -> str:
    """Identify independent zones and return the target's reported heat."""
    # A bridged or extended area has its own selector and state on this model.
    for zone_id in appliance.options[ZONE].enum or {}:
        if zone_id in ZONES.values():
            continue
        if _live_value(appliance, f"{ZONE_STATUS}{zone_id}.State") not in (
            "Off",
            "NotSelectable",
            "ResiduelHeat",
        ):
            msg = "A joined or extended cooking zone is in use"
            raise ServiceValidationError(msg)

    active: dict[str, str] = {}
    for label, zone_id in ZONES.items():
        prefix = f"{ZONE_STATUS}{zone_id}"
        state = _live_value(appliance, f"{prefix}.State")
        heat = _live_value(appliance, f"{prefix}.PowerLevel")
        if _live_value(appliance, f"{prefix}.JoinZone") is not False:
            msg = f"{label} is not an independent zone"
            raise ServiceValidationError(msg)
        if state == "Active" and isinstance(heat, str) and heat != "Off":
            active[label] = heat
        elif state not in ("Off", "ResiduelHeat") or heat != "Off":
            msg = f"The reported state and heat do not identify {label} as active or off"
            raise ServiceValidationError(msg)

    operation = "Run" if active else "Ready"
    if _live_value(appliance, "BSH.Common.Status.OperationState") != operation:
        msg = "The panel and cooking zone states do not agree"
        raise ServiceValidationError(msg)
    if active and _live_value(appliance, "BSH.Common.Root.ActiveProgram") != program.uid:
        msg = "The active program must be the hob power program"
        raise ServiceValidationError(msg)
    # With several zones the global program does not tell which mode each zone uses.
    if len(active) > 1:
        for label in active:
            if _live_value(appliance, f"{ZONE_STATUS}{ZONES[label]}.ActiveProgram") != program.uid:
                msg = f"{label} is not running the normal power program"
                raise ServiceValidationError(msg)
    return active.get(zone, "Off")


def _remaining(appliance: HomeAppliance, zone: str) -> int:
    """Read this zone's current countdown, allowing untimed cooking."""
    prefix = f"{ZONE_STATUS}{ZONES[zone]}"
    duration = _live_value(appliance, f"{prefix}.Duration")
    remaining = _live_value(appliance, f"{prefix}.RemainingProgramTime")
    if (
        type(duration) is int
        and type(remaining) is int
        and (0 < remaining <= duration or remaining == duration == 0)
    ):
        return remaining
    msg = "The hob has not reported a consistent timer for the target zone"
    raise ServiceValidationError(msg)


def _zone_options(
    appliance: HomeAppliance, call: ServiceCall, program: Program, *, stopping: bool
) -> dict[str, str | int | bool]:
    """Fill omitted fields solely from the zone named in this call."""
    zone = call.data["zone"]
    current_heat = _zone_heat(appliance, zone, program)
    heat = call.data.get("power_level")
    duration = call.data.get("duration")
    if stopping:
        if current_heat == "Off":
            msg = "The target zone is already off"
            raise ServiceValidationError(msg)
        heat = "Off"
    elif heat == "Off" or (heat is None and duration is None):
        msg = "Select a heat level or timer, or use the zone off action"
        raise ServiceValidationError(msg)
    elif heat is None:
        if current_heat == "Off":
            msg = "A timer-only change needs an active target zone"
            raise ServiceValidationError(msg)
        heat = current_heat
    if duration is None:
        # Inactive zones can retain the previous pan's timer after stopping.
        duration = 0 if current_heat == "Off" else _remaining(appliance, zone)
    return {ZONE: zone, HEAT: heat, DURATION: duration, JOIN: False}


def _check_limits(appliance: HomeAppliance, options: dict[int, str | int | float | bool]) -> None:
    """Honor live limits, including the panel's current permission for Boost."""
    for name in (HEAT, DURATION):
        option = appliance.options[name]
        value = options[option.uid]
        if (option.min is not None and value < option.min) or (
            option.max is not None and value > option.max
        ):
            msg = f"{name} is outside the hob's current limits"
            raise ServiceValidationError(msg)
        if option.step:
            steps = (value - (option.min or 0)) / option.step
            if not math.isclose(steps, round(steps), abs_tol=1e-8):
                msg = f"{name} does not match the hob's current step"
                raise ServiceValidationError(msg)


def register_hob_selection(hass: HomeAssistant) -> None:
    """Register single-request, panel-confirmed cooking zone actions."""
    sending: set[str] = set()

    @error_decorator
    async def handle_selection(call: ServiceCall, *, stopping: bool = False) -> None:
        entry = await get_config_entry_from_call(hass, call)
        runtime = entry.runtime_data
        if not runtime.coordinator.connected:
            msg = "The hob is disconnected"
            raise ServiceValidationError(msg)
        device_id = call.data["device_id"]
        if device_id in sending:
            msg = "A selection for this hob is already being sent"
            raise ServiceValidationError(msg)
        appliance = runtime.appliance
        program = _power_program(appliance)
        requested = _zone_options(appliance, call, program, stopping=stopping)
        try:
            options = encode_program_options(
                appliance, entry.data[CONF_DESCRIPTION], program, requested
            )
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
        _check_limits(appliance, options)
        sending.add(device_id)
        try:
            await program.select(options, override_options=True)
        except CodeResponsError as exc:
            msg = f"Hob selection returned {exc.code} ({exc.message})"
            raise ServiceValidationError(msg) from exc
        finally:
            sending.remove(device_id)

    target_fields = {vol.Required("device_id"): str, vol.Required("zone"): vol.In(ZONES)}
    hass.services.async_register(
        DOMAIN,
        "select_hob_power_program",
        handle_selection,
        schema=vol.Schema(
            {**target_fields, vol.Optional("power_level"): str, vol.Optional("duration"): int}
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "select_hob_zone_off",
        partial(handle_selection, stopping=True),
        schema=vol.Schema(target_fields),
    )
