"""Tests for RoomMind voice fast-paths, spatial satellite context, and LLM tools."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.components.homeassistant import exposed_entities
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.capability_executor import (
    async_try_execute_local_capability,
    local_action_candidate,
)
from custom_components.llm_gateway.conversation import (
    _filter_visible_tools,
    _resolve_satellite_area_id,
)
from custom_components.llm_gateway.roommind_tools import (
    ROOMMIND_CONTROL_TOOL_NAME,
    ROOMMIND_STATUS_TOOL_NAME,
)
from custom_components.llm_gateway.tools_registry import (
    enabled_external_tools,
    execute_external_tools,
    find_external_tool,
)


def _setup_bedroom_roommind(hass: HomeAssistant):
    woshi = ar.async_get(hass).async_create("卧室")
    ar.async_get(hass).async_create("客厅")
    ent_reg = er.async_get(hass)

    sat = ent_reg.async_get_or_create(
        "assist_satellite", "wyoming", "kukui", suggested_object_id="kukui"
    )
    ent_reg.async_update_entity(sat.entity_id, area_id=woshi.id)

    comfort = ent_reg.async_get_or_create(
        "climate",
        "roommind",
        f"roommind_{woshi.id}_comfort",
        suggested_object_id=f"roommind_{woshi.id}_comfort",
    )
    ctrl_global = ent_reg.async_get_or_create(
        "switch",
        "roommind",
        "roommind_climate_control",
        suggested_object_id="roommind_climate_control",
    )
    ctrl_room = ent_reg.async_get_or_create(
        "switch",
        "roommind",
        f"roommind_{woshi.id}_climate_control",
        suggested_object_id=f"roommind_{woshi.id}_climate_control",
    )
    mode_sel = ent_reg.async_get_or_create(
        "select",
        "roommind",
        f"roommind_{woshi.id}_climate_mode",
        suggested_object_id=f"roommind_{woshi.id}_climate_mode",
    )
    ac = ent_reg.async_get_or_create(
        "climate",
        "tcl_udp_ac",
        "tcl_ac_2",
        suggested_object_id="tcl_air_conditioner_2",
    )
    ent_reg.async_update_entity(ac.entity_id, area_id=woshi.id)

    for eid in (comfort.entity_id, ctrl_global.entity_id, ctrl_room.entity_id, ac.entity_id):
        exposed_entities.async_expose_entity(hass, "conversation", eid, should_expose=True)

    hass.states.async_set(ctrl_global.entity_id, "on")
    hass.states.async_set(ctrl_room.entity_id, "on")
    hass.states.async_set(mode_sel.entity_id, "heat_only")
    hass.states.async_set(
        comfort.entity_id,
        "auto",
        {
            "current_temperature": 23.0,
            "temperature": 23.0,
            "heat_target": 23.0,
            "cool_target": 25.0,
            "observation_status": "unknown",
            "estimated_hvac_action": "heating",
            "climate_mode": "heat_only",
            "climate_control_enabled": True,
        },
    )
    hass.states.async_set(
        ac.entity_id,
        "heat",
        {"friendly_name": "卧室空调", "current_temperature": 29.0, "temperature": 29.0},
    )
    return woshi, sat, comfort, ctrl_global, ctrl_room, ac


async def test_satellite_default_area_resolves_implicit_room_and_respects_global(
    hass: HomeAssistant,
) -> None:
    woshi, sat, comfort, ctrl_global, ctrl_room, _ac = _setup_bedroom_roommind(hass)
    calls: list[tuple[str, str, dict]] = []

    async def record_svc(domain: str, service: str, data: dict):
        calls.append((domain, service, dict(data)))

    async def handle_set_override(call):
        await record_svc("roommind", "set_override", call.data)

    async def handle_turn_off(call):
        await record_svc("switch", "turn_off", call.data)

    hass.services.async_register("roommind", "set_override", handle_set_override)
    hass.services.async_register("switch", "turn_off", handle_turn_off)

    ui = SimpleNamespace(satellite_id=sat.entity_id, device_id="")
    default_area = _resolve_satellite_area_id(hass, ui)
    assert default_area == woshi.id

    # Implicit room temperature without naming "卧室"
    res_temp = await async_try_execute_local_capability(
        hass,
        "把温度调到25度两小时",
        decide_route("把温度调到25度两小时"),
        default_area_id=default_area,
    )
    assert res_temp is not None and res_temp.status == "executed"
    assert calls[-1] == (
        "roommind",
        "set_override",
        {
            "area_id": woshi.id,
            "override_type": "custom",
            "temperature": 25.0,
            "duration_hours": 2.0,
        },
    )

    # Implicit "关闭自动温控" targets current room, while "关闭全屋自动温控" hits global switch
    res_room_off = await async_try_execute_local_capability(
        hass,
        "关闭自动温控",
        decide_route("关闭自动温控"),
        default_area_id=default_area,
    )
    assert res_room_off is not None and res_room_off.status == "executed"
    assert calls[-1] == ("switch", "turn_off", {"entity_id": [ctrl_room.entity_id]})

    res_global_off = await async_try_execute_local_capability(
        hass,
        "关闭全屋自动温控",
        decide_route("关闭全屋自动温控"),
        default_area_id=default_area,
    )
    assert res_global_off is not None and res_global_off.status == "executed"
    assert calls[-1] == ("switch", "turn_off", {"entity_id": [ctrl_global.entity_id]})


async def test_policy_first_ac_setpoint_and_ac_turn_off_in_roommind_room(
    hass: HomeAssistant,
) -> None:
    woshi, _sat, _comfort, _ctrl_global, ctrl_room, ac = _setup_bedroom_roommind(hass)
    calls: list[tuple[str, str, dict]] = []

    hass.services.async_register(
        "roommind",
        "set_override",
        lambda c: calls.append(("roommind", "set_override", dict(c.data))),
    )
    hass.services.async_register(
        "switch",
        "turn_off",
        lambda c: calls.append(("switch", "turn_off", dict(c.data))),
    )
    hass.services.async_register(
        "climate",
        "turn_off",
        lambda c: calls.append(("climate", "turn_off", dict(c.data))),
    )
    hass.services.async_register(
        "climate",
        "set_temperature",
        lambda c: calls.append(("climate", "set_temperature", dict(c.data))),
    )

    # Saying "把卧室空调调到24度" routes through RoomMind policy instead of raw AC
    res_set = await async_try_execute_local_capability(
        hass, "把卧室空调调到24度", decide_route("把卧室空调调到24度"), default_area_id=woshi.id
    )
    assert res_set is not None and res_set.status == "executed"
    assert calls[-1][0:2] == ("roommind", "set_override")
    assert calls[-1][2]["temperature"] == 24.0
    assert calls[-1][2]["duration_hours"] == 4.0

    # Saying "关闭卧室空调" pauses RoomMind room control FIRST, then turns off AC
    calls.clear()
    res_off = await async_try_execute_local_capability(
        hass, "关闭卧室空调", decide_route("关闭卧室空调"), default_area_id=woshi.id
    )
    assert res_off is not None and res_off.status == "executed"
    assert "暂停" in res_off.speech
    assert calls == [
        ("switch", "turn_off", {"entity_id": [ctrl_room.entity_id]}),
        ("climate", "turn_off", {"entity_id": [ac.entity_id]}),
    ]


async def test_relative_subjective_clear_and_sleep_voice_fast_paths(
    hass: HomeAssistant,
) -> None:
    woshi, _sat, _comfort, _ctrl_global, _ctrl_room, _ac = _setup_bedroom_roommind(hass)
    calls: list[tuple[str, str, dict]] = []

    for svc in ("set_override", "clear_override", "sleep_action"):
        hass.services.async_register(
            "roommind",
            svc,
            lambda c, _svc=svc: calls.append(("roommind", _svc, dict(c.data))),
        )

    for text, expected in [
        ("把温度调高一度", ("set_override", 24.0)),
        ("我有点冷", ("set_override", 24.0)),
        ("恢复日程", ("clear_override", None)),
        ("预热电热毯", ("sleep_action", "pre_warm")),
        ("准备睡觉了", ("sleep_action", "sleep_now")),
        ("今晚别开电热毯", ("sleep_action", "skip_tonight")),
    ]:
        res = await async_try_execute_local_capability(
            hass, text, decide_route(text), default_area_id=woshi.id
        )
        assert res is not None, f"Expected execution for {text!r}"
        assert res.status == "executed", f"Failed for {text!r}: {res.reason}"
        svc_name, payload = calls[-1][1], calls[-1][2]
        assert svc_name == expected[0]
        if svc_name == "set_override":
            assert payload["temperature"] == expected[1]
        elif svc_name == "sleep_action":
            assert payload["action"] == expected[1]

    # Ensure volume command does not collide with room_adjust_temperature
    vol_cand = local_action_candidate("把客厅音箱音量调高")
    assert vol_cand is not None and vol_cand.action == "volume_up"


async def test_paused_roommind_returns_actionable_guidance(hass: HomeAssistant) -> None:
    woshi, _sat, comfort, _ctrl_global, ctrl_room, _ac = _setup_bedroom_roommind(hass)
    hass.states.async_set(ctrl_room.entity_id, "off")
    hass.states.async_set(comfort.entity_id, "unavailable")

    res = await async_try_execute_local_capability(
        hass, "把卧室温度调到24度", decide_route("把卧室温度调到24度"), default_area_id=woshi.id
    )
    assert res is not None
    assert res.status == "error"
    assert res.reason == "roommind_paused"
    assert "自动温控" in res.speech


async def test_roommind_llm_tools_registration_visibility_and_execution(
    hass: HomeAssistant,
) -> None:
    woshi, _sat, _comfort, _ctrl_global, _ctrl_room, _ac = _setup_bedroom_roommind(hass)
    calls: list[tuple[str, dict]] = []
    hass.services.async_register(
        "roommind", "set_override", lambda c: calls.append(("set_override", dict(c.data)))
    )

    tools = enabled_external_tools({}, hass=hass)
    names = {t.name for t in tools}
    assert {ROOMMIND_STATUS_TOOL_NAME, ROOMMIND_CONTROL_TOOL_NAME} <= names

    route_state = decide_route("卧室为什么还在制热？")
    route_ctrl = decide_route("客厅空调提示怎么回事")
    specs = [
        spec
        for t in tools
        for spec in (t.build_specs({}, hass=hass) if t.requires_hass else t.build_specs({}))
    ]
    visible_names = {
        s["function"]["name"]
        for s in (_filter_visible_tools(specs, route_state) or [])
    }
    assert ROOMMIND_STATUS_TOOL_NAME in visible_names
    knowledge_route = decide_route("李白是谁？")
    assert (_filter_visible_tools(specs, knowledge_route) or []) == []

    status_call = SimpleNamespace(
        id="tc1", tool_name=ROOMMIND_STATUS_TOOL_NAME, tool_args={"area": "卧室"}
    )
    ctrl_call = SimpleNamespace(
        id="tc2",
        tool_name=ROOMMIND_CONTROL_TOOL_NAME,
        tool_args={
            "action": "set_override",
            "area": "卧室",
            "temperature": 24.5,
            "duration_hours": 2,
        },
    )
    results = await execute_external_tools(
        [
            (status_call, find_external_tool(ROOMMIND_STATUS_TOOL_NAME)),
            (ctrl_call, find_external_tool(ROOMMIND_CONTROL_TOOL_NAME)),
        ],
        session=None,
        options={},
        hass=hass,
    )
    assert results[0][1]["rooms"][0]["area_id"] == woshi.id
    assert results[0][1]["rooms"][0]["climate_mode"] == "heat_only"
    assert results[1][1]["ok"] is True
    assert calls == [
        (
            "set_override",
            {
                "area_id": woshi.id,
                "override_type": "custom",
                "temperature": 24.5,
                "duration_hours": 2.0,
            },
        )
    ]
