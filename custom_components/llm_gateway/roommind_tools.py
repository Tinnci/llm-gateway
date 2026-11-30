"""Gateway-native OpenAI tools for RoomMind inspection and control."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import Context
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

ROOMMIND_STATUS_TOOL_NAME = "roommind_get_status"
ROOMMIND_CONTROL_TOOL_NAME = "roommind_control"

_ALLOWED_MODES = ("auto", "cool_only", "heat_only", "dry", "fan_only", "off")
_ALLOWED_SLEEP_ACTIONS = (
    "pre_warm",
    "sleep_now",
    "skip_tonight",
    "clear",
    "set_gears",
    "toggle_power",
)


def is_roommind_available(hass: HomeAssistant | None) -> bool:
    """Return True when RoomMind entities or services are loaded in Home Assistant."""
    if hass is None:
        return False
    services = getattr(hass, "services", None)
    if services is not None and callable(getattr(services, "has_service", None)):
        if services.has_service("roommind", "set_override"):
            return True
    states = getattr(hass, "states", None)
    if states is not None and states.get("switch.roommind_climate_control") is not None:
        return True
    return False


def roommind_tool_specs(tool_name: str, hass: HomeAssistant | None = None) -> list[dict[str, Any]]:
    """Build OpenAI tool schema for RoomMind inspection or control."""
    if not is_roommind_available(hass):
        return []
    if tool_name == ROOMMIND_STATUS_TOOL_NAME:
        return [
            {
                "type": "function",
                "function": {
                    "name": ROOMMIND_STATUS_TOOL_NAME,
                    "description": (
                        "Read current RoomMind smart climate status for one room or the whole home, "
                        "including room temperature, heat/cool comfort targets, climate mode (auto/heat_only/cool_only), "
                        "override/hold state, observation or soft thermal load stage, mold risk, sleep phase, and switches."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "area": {
                                "type": "string",
                                "description": "Optional room area ID or Chinese/English room name (e.g. 'wo_shi' or '卧室'). Leave empty for all rooms.",
                            }
                        },
                        "required": [],
                    },
                },
            }
        ]
    if tool_name == ROOMMIND_CONTROL_TOOL_NAME:
        return [
            {
                "type": "function",
                "function": {
                    "name": ROOMMIND_CONTROL_TOOL_NAME,
                    "description": (
                        "Control RoomMind smart climate policy or bedroom sleep/heated-blanket state safely without "
                        "fighting the 30s MPC loop. Supports setting timed or permanent temperature overrides, clearing overrides, "
                        "switching HVAC climate mode, pausing/resuming RoomMind auto-control, toggling 24/7 silent HVAC or vacation mode, "
                        "and running sleep_action (pre_warm/sleep_now/skip_tonight/clear/set_gears)."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": [
                                    "set_override",
                                    "clear_override",
                                    "set_climate_mode",
                                    "set_climate_control",
                                    "set_vacation",
                                    "set_silent_hvac",
                                    "sleep_action",
                                ],
                                "description": "RoomMind policy or sleep operation to run.",
                            },
                            "area": {
                                "type": "string",
                                "description": "Room area ID or name (e.g. 'wo_shi' or '卧室'). Optional for whole-home actions.",
                            },
                            "temperature": {
                                "type": "number",
                                "description": "Target temperature in Celsius for set_override or set_vacation.",
                            },
                            "override_type": {
                                "type": "string",
                                "enum": ["custom", "boost", "eco"],
                                "description": "Override preset type for set_override.",
                            },
                            "duration_hours": {
                                "type": "number",
                                "description": "Optional duration in hours (0 for permanent hold).",
                            },
                            "climate_mode": {
                                "type": "string",
                                "enum": list(_ALLOWED_MODES),
                                "description": "Target mode for set_climate_mode.",
                            },
                            "enabled": {
                                "type": "boolean",
                                "description": "Enable/disable flag for set_climate_control, set_vacation, or set_silent_hvac.",
                            },
                            "sleep_action": {
                                "type": "string",
                                "enum": list(_ALLOWED_SLEEP_ACTIONS),
                                "description": "Action when main action is sleep_action.",
                            },
                            "gear_a": {"type": "integer", "description": "Optional blanket Zone A gear (0-9)."},
                            "gear_b": {"type": "integer", "description": "Optional blanket Zone B gear (0-9)."},
                        },
                        "required": ["action"],
                    },
                },
            }
        ]
    return []


def _resolve_area_id(hass: HomeAssistant, area_hint: str) -> str:
    hint = str(area_hint or "").strip()
    if not hint:
        return ""
    try:
        areas = ar.async_get(hass).async_list_areas()
    except Exception:  # noqa: BLE001
        return hint
    lowered = hint.casefold()
    for area in areas:
        if area.id.casefold() == lowered or area.name.casefold() == lowered:
            return area.id
        if any(str(alias).casefold() == lowered for alias in (area.aliases or ())):
            return area.id
    for area in areas:
        names = (area.id, area.name, *(area.aliases or ()))
        if any(lowered in str(n).casefold() or str(n).casefold() in lowered for n in names if n):
            return area.id
    return hint


def _collect_room_snapshot(hass: HomeAssistant, area_id: str) -> dict[str, Any]:
    ent_reg = er.async_get(hass) if getattr(hass, "data", None) is not None else None
    comfort_eid = (
        ent_reg.async_get_entity_id("climate", "roommind", f"roommind_{area_id}_comfort")
        if ent_reg is not None
        else None
    ) or f"climate.roommind_{area_id}_comfort"
    mode_eid = (
        ent_reg.async_get_entity_id("select", "roommind", f"roommind_{area_id}_climate_mode")
        if ent_reg is not None
        else None
    ) or f"select.roommind_{area_id}_climate_mode"
    ctrl_eid = (
        ent_reg.async_get_entity_id("switch", "roommind", f"roommind_{area_id}_climate_control")
        if ent_reg is not None
        else None
    ) or f"switch.roommind_{area_id}_climate_control"
    mold_eid = (
        ent_reg.async_get_entity_id("sensor", "roommind", f"roommind_{area_id}_mold_risk")
        if ent_reg is not None
        else None
    ) or f"sensor.roommind_{area_id}_mold_risk"

    comfort = hass.states.get(comfort_eid)
    mode_st = hass.states.get(mode_eid)
    ctrl_st = hass.states.get(ctrl_eid)
    mold_st = hass.states.get(mold_eid)
    attrs = dict(comfort.attributes) if comfort is not None else {}
    return {
        "area_id": area_id,
        "comfort_entity_id": comfort_eid,
        "comfort_state": comfort.state if comfort else "missing",
        "climate_control_enabled": (ctrl_st.state == "on") if ctrl_st else attrs.get("climate_control_enabled"),
        "climate_mode": mode_st.state if mode_st else attrs.get("climate_mode"),
        "current_temperature": attrs.get("current_temperature"),
        "target_temperature": attrs.get("temperature"),
        "heat_target": attrs.get("heat_target"),
        "cool_target": attrs.get("cool_target"),
        "preset_mode": attrs.get("preset_mode"),
        "override_active": attrs.get("override_active"),
        "override_temperature": attrs.get("override_temperature"),
        "override_until": attrs.get("override_until"),
        "override_suppressed": attrs.get("override_suppressed"),
        "observation_status": attrs.get("observation_status"),
        "hvac_action": attrs.get("hvac_action"),
        "estimated_hvac_action": attrs.get("estimated_hvac_action"),
        "thermal_load_stage": attrs.get("thermal_load_stage"),
        "dispatch_status": attrs.get("dispatch_status"),
        "sleep_phase": attrs.get("sleep_phase"),
        "mold_risk": mold_st.state if mold_st else None,
    }


async def async_execute_roommind_status_tool(
    hass: HomeAssistant,
    _options: dict[str, Any],
    tool_call: Any,
) -> dict[str, Any]:
    """Return live RoomMind state across one room or all configured rooms."""
    args = dict(getattr(tool_call, "tool_args", None) or {})
    area_id = _resolve_area_id(hass, str(args.get("area") or ""))

    room_ids: list[str] = []
    if area_id:
        room_ids.append(area_id)
    else:
        for st in hass.states.async_all("climate"):
            if st.entity_id.startswith("climate.roommind_") and st.entity_id.endswith("_comfort"):
                aid = st.entity_id.removeprefix("climate.roommind_").removesuffix("_comfort")
                if aid and aid not in room_ids:
                    room_ids.append(aid)

    global_ctrl = hass.states.get("switch.roommind_climate_control")
    global_silent = hass.states.get("switch.roommind_silent_hvac")
    global_vacation = hass.states.get("switch.roommind_vacation")
    return {
        "global": {
            "climate_control_active": global_ctrl.state if global_ctrl else "unknown",
            "silent_hvac_control": global_silent.state if global_silent else "unknown",
            "vacation_mode": global_vacation.state if global_vacation else "unknown",
        },
        "rooms": [_collect_room_snapshot(hass, aid) for aid in room_ids],
    }


async def async_execute_roommind_control_tool(  # noqa: PLR0911
    hass: HomeAssistant,
    _options: dict[str, Any],
    tool_call: Any,
) -> dict[str, Any]:
    """Execute one RoomMind domain service cleanly."""
    args = dict(getattr(tool_call, "tool_args", None) or {})
    action = str(args.get("action") or "").strip()
    area_id = _resolve_area_id(hass, str(args.get("area") or ""))
    ctx = Context()

    try:
        if action == "set_override":
            if not area_id:
                return {"error": "area_required"}
            data: dict[str, Any] = {
                "area_id": area_id,
                "override_type": str(args.get("override_type") or "custom"),
            }
            if args.get("temperature") is not None:
                data["temperature"] = float(args["temperature"])
            if args.get("duration_hours") is not None:
                data["duration_hours"] = float(args["duration_hours"])
            await hass.services.async_call("roommind", "set_override", data, blocking=True, context=ctx)
        elif action == "clear_override":
            if not area_id:
                return {"error": "area_required"}
            await hass.services.async_call("roommind", "clear_override", {"area_id": area_id}, blocking=True, context=ctx)
        elif action == "set_climate_mode":
            if not area_id:
                return {"error": "area_required"}
            mode = str(args.get("climate_mode") or "")
            if mode not in _ALLOWED_MODES:
                return {"error": "invalid_climate_mode"}
            await hass.services.async_call(
                "roommind",
                "set_climate_mode",
                {"area_id": area_id, "climate_mode": mode},
                blocking=True,
                context=ctx,
            )
        elif action == "set_climate_control":
            data = {"enabled": bool(args.get("enabled", True))}
            if area_id:
                data["area_id"] = area_id
            await hass.services.async_call("roommind", "set_climate_control", data, blocking=True, context=ctx)
        elif action == "set_vacation":
            data = {"enabled": bool(args.get("enabled", False))}
            if args.get("temperature") is not None:
                data["temperature"] = float(args["temperature"])
            if args.get("duration_hours") is not None:
                data["duration_hours"] = float(args["duration_hours"])
            await hass.services.async_call("roommind", "set_vacation", data, blocking=True, context=ctx)
        elif action == "set_silent_hvac":
            data = {"enabled": bool(args.get("enabled", True))}
            if area_id:
                data["area_id"] = area_id
            await hass.services.async_call("roommind", "set_silent_hvac", data, blocking=True, context=ctx)
        elif action == "sleep_action":
            if not area_id:
                return {"error": "area_required"}
            sleep_act = str(args.get("sleep_action") or "").strip()
            if sleep_act not in _ALLOWED_SLEEP_ACTIONS:
                return {"error": "invalid_sleep_action"}
            data = {"area_id": area_id, "action": sleep_act}
            if args.get("gear_a") is not None:
                data["gear_a"] = int(args["gear_a"])
            if args.get("gear_b") is not None:
                data["gear_b"] = int(args["gear_b"])
            await hass.services.async_call("roommind", "sleep_action", data, blocking=True, context=ctx)
        else:
            return {"error": f"unsupported_action:{action}"}
    except Exception as err:  # noqa: BLE001
        return {"error": f"{type(err).__name__}: {err}"}

    result: dict[str, Any] = {"ok": True, "action": action, "area_id": area_id}
    if area_id:
        result["room"] = _collect_room_snapshot(hass, area_id)
    return result
