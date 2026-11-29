"""Tests for RoomMind global/room smart climate voice control & state queries."""

from __future__ import annotations

import pytest
from homeassistant.components.homeassistant import exposed_entities
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.capability_executor import (
    async_try_execute_local_capability,
    local_action_candidate,
    roommind_control_candidate,
)
from custom_components.llm_gateway.static_context import render_scalar_state_answer


@pytest.mark.parametrize(
    ("text", "expected_option"),
    [
        ("关闭自动温控", "climate_control_off"),
        ("暂停智能温控", "climate_control_off"),
        ("关闭 RoomMind", "climate_control_off"),
        ("关闭全屋自动温控", "climate_control_off"),
        ("打开全屋温控", "climate_control_on"),
        ("恢复智能调温", "climate_control_on"),
        ("turn off smart climate control", "climate_control_off"),
        ("turn on smart climate control", "climate_control_on"),
        ("开启度假模式", "vacation_on"),
        ("关闭度假模式", "vacation_off"),
        ("turn on vacation mode", "vacation_on"),
        ("把卧室自动温控改成制冷", "mode:cool_only"),
        ("把卧室 2 运行模式设为制热", "mode:heat_only"),
    ],
)
def test_roommind_control_candidate_and_low_risk_routing(
    text: str, expected_option: str
) -> None:
    candidate = roommind_control_candidate(text)
    assert candidate is not None
    assert candidate.action == "roommind_control_set"
    assert candidate.option == expected_option

    route = decide_route(text)
    assert route.task_family == "home_control"
    assert route.route == "local_action"
    assert route.risk == "low"


@pytest.mark.parametrize(
    ("text", "expected_action", "expected_domain"),
    [
        ("关闭卧室空调", "turn_off", "climate"),
        ("把卧室温度调到25度", "room_set_temperature", "climate"),
        ("把卧室空调静音", "hvac_silent_set", "select"),
        ("关闭卧室自动温控", "roommind_control_set", "switch"),
    ],
)
def test_roommind_control_coexists_with_ac_room_temp_and_silent(
    text: str, expected_action: str, expected_domain: str
) -> None:
    candidate = local_action_candidate(text)
    assert candidate is not None
    assert candidate.action == expected_action
    assert candidate.domain == expected_domain


async def test_global_and_room_smart_climate_control_execution(hass) -> None:
    calls: list[tuple[str, str, str]] = []
    ar.async_get(hass).async_create("客厅")
    woshi = ar.async_get(hass).async_create("卧室")
    woshi2 = ar.async_get(hass).async_create("卧室 2")
    ent_reg = er.async_get(hass)

    g_sw = ent_reg.async_get_or_create(
        "switch",
        "roommind",
        "roommind_climate_control",
        suggested_object_id="roommind_climate_control",
    )
    r1_sw = ent_reg.async_get_or_create(
        "switch",
        "roommind",
        f"roommind_{woshi.id}_climate_control",
        suggested_object_id="roommind_wo_shi_climate_control",
    )
    r2_sw = ent_reg.async_get_or_create(
        "switch",
        "roommind",
        f"roommind_{woshi2.id}_climate_control",
        suggested_object_id="roommind_wo_shi_2_climate_control",
    )
    vac_sw = ent_reg.async_get_or_create(
        "switch",
        "roommind",
        "roommind_vacation",
        suggested_object_id="roommind_vacation",
    )
    r1_mode = ent_reg.async_get_or_create(
        "select",
        "roommind",
        f"roommind_{woshi.id}_climate_mode",
        suggested_object_id="roommind_wo_shi_climate_mode",
    )

    for eid in (g_sw.entity_id, r1_sw.entity_id, r2_sw.entity_id, vac_sw.entity_id):
        hass.states.async_set(eid, "on")
        exposed_entities.async_expose_entity(
            hass, "conversation", eid, should_expose=True
        )
    hass.states.async_set(r1_mode.entity_id, "auto")
    hass.states.async_set("climate.tcl_air_conditioner_2", "off")

    async def handle_turn_on(call):
        calls.extend(("switch.turn_on", eid, "") for eid in call.data["entity_id"])

    async def handle_turn_off(call):
        calls.extend(("switch.turn_off", eid, "") for eid in call.data["entity_id"])

    async def handle_select(call):
        calls.extend(
            ("select.select_option", eid, call.data["option"])
            for eid in call.data["entity_id"]
        )

    hass.services.async_register("switch", "turn_on", handle_turn_on)
    hass.services.async_register("switch", "turn_off", handle_turn_off)
    hass.services.async_register("select", "select_option", handle_select)

    for phrase in (
        "暂停全屋自动温控",
        "开启卧室 2 自动温控",
        "关闭卧室自动温控",
        "开启度假模式",
        "把卧室自动温控改成制冷",
    ):
        res = await async_try_execute_local_capability(
            hass, phrase, decide_route(phrase)
        )
        assert res is not None
        assert res.status == "executed"

    assert calls == [
        ("switch.turn_off", g_sw.entity_id, ""),
        ("switch.turn_on", r2_sw.entity_id, ""),
        ("switch.turn_off", r1_sw.entity_id, ""),
        ("switch.turn_on", vac_sw.entity_id, ""),
        ("select.select_option", r1_mode.entity_id, "cool_only"),
    ]


@pytest.mark.parametrize(
    ("query", "expected_area", "expected_snippet", "excluded_snippet"),
    [
        ("全屋自动温控开着吗？", "", "全屋自动温控", "卧室"),
        ("RoomMind 开着吗？", "", "全屋自动温控", "卧室"),
        ("卧室自动温控开着吗？", "卧室", "卧室自动温控", "关着"),
        ("卧室 2 温控开着吗？", "卧室 2", "卧室 2 自动温控", "开着"),
        ("度假模式开着吗？", "", "度假模式", "自动温控"),
    ],
)
def test_roommind_state_queries_distinguish_global_and_numbered_rooms(
    query: str,
    expected_area: str,
    expected_snippet: str,
    excluded_snippet: str,
) -> None:
    assert roommind_control_candidate(query) is None
    route = decide_route(query)
    assert route.task_family == "home_state"
    assert route.task_type == "device_state_query"
    assert route.metadata["domain"] == "switch"
    assert route.metadata["area"] == expected_area

    live_ctx = {
        "result": (
            "Live Context: An overview of the areas and the devices in this smart "
            "home:\n"
            "- names: 全屋自动温控, 自动温控, 智能温控, RoomMind主开关\n"
            "  domain: switch\n"
            "  state: 'on'\n"
            "- names: 卧室自动温控, 卧室智能温控\n"
            "  domain: switch\n"
            "  state: 'on'\n"
            "  areas: 卧室\n"
            "- names: 卧室 2 自动温控, 卧室2自动温控\n"
            "  domain: switch\n"
            "  state: 'off'\n"
            "  areas: 卧室 2\n"
            "- names: 度假模式, 离家度假模式\n"
            "  domain: switch\n"
            "  state: 'off'\n"
        )
    }
    rendered = render_scalar_state_answer(
        query,
        live_ctx,
        task_type="device_state_query",
        route_decision=route,
    )
    assert rendered is not None
    assert rendered.answerable is True
    assert expected_snippet in rendered.speech
    assert excluded_snippet not in rendered.speech
