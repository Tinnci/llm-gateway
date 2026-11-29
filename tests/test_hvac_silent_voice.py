"""Tests for 24/7 silent HVAC & per-AC beep policy voice routing and execution."""

from __future__ import annotations

import pytest
from homeassistant.components.homeassistant import exposed_entities
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.capability_executor import (
    async_try_execute_local_capability,
    hvac_silent_candidate,
    local_action_candidate,
)
from custom_components.llm_gateway.static_context import render_scalar_state_answer


@pytest.mark.parametrize(
    ("text", "expected_mute", "expected_option"),
    [
        ("把空调提示音关了", True, ""),
        ("关闭空调声音", True, ""),
        ("开启空调静音模式", True, ""),
        ("把全屋空调提示音关了", True, ""),
        ("开启全屋空调静音", True, ""),
        ("mute AC beep", True, ""),
        ("turn on silent HVAC", True, ""),
        ("恢复空调提示音", False, ""),
        ("打开空调提示音", False, ""),
        ("关闭空调静音", False, ""),
        ("取消空调静音", False, ""),
        ("unmute AC beep", False, ""),
        ("turn off silent HVAC", False, ""),
        ("把卧室空调设为自动化静音", True, "silent_automations"),
    ],
)
def test_hvac_silent_candidate_parses_global_and_room_phrases(
    text: str, *, expected_mute: bool, expected_option: str
) -> None:
    candidate = hvac_silent_candidate(text)
    assert candidate is not None
    assert candidate.action == "hvac_silent_set"
    assert candidate.mute is expected_mute
    assert candidate.option == expected_option

    route = decide_route(text)
    assert route.task_family == "home_control"
    assert route.route == "local_action"
    assert route.risk == "low"


@pytest.mark.parametrize(
    ("text", "expected_family", "expected_action"),
    [
        ("把卧室空调静音", "home_control", "hvac_silent_set"),
        ("把卧室音箱静音", "volume_control", "volume_mute"),
        ("关闭卧室空调", "home_control", "turn_off"),
    ],
)
def test_hvac_silent_does_not_misroute_media_or_climate_power(
    text: str, expected_family: str, expected_action: str
) -> None:
    route = decide_route(text)
    assert route.task_family == expected_family
    candidate = local_action_candidate(text)
    assert candidate is not None
    assert candidate.action == expected_action


@pytest.mark.parametrize("text", ["空调静音开着吗？", "空调提示音关了吗？"])
def test_hvac_silent_state_question_routes_to_silent_switch(text: str) -> None:
    assert hvac_silent_candidate(text) is None
    route = decide_route(text)
    assert route.task_family == "home_state"
    assert route.task_type == "device_state_query"
    assert route.metadata["domain"] == "switch"
    assert route.metadata["device_hint"] == "空调静音"


def test_render_hvac_silent_state_without_success_flag_and_aliases() -> None:
    live_ctx = {
        "result": (
            "Live Context: An overview of the areas and the devices in this smart "
            "home:\n"
            "- names: 空调静音, 空调静音模式, mute AC\n"
            "    beeps\n"
            "  domain: switch\n"
            "  state: 'on'\n"
        )
    }
    route = decide_route("空调静音开着吗？")
    rendered = render_scalar_state_answer(
        "空调静音开着吗？",
        live_ctx,
        task_type="device_state_query",
        route_decision=route,
    )
    assert rendered is not None
    assert rendered.answerable is True
    assert rendered.speech.startswith("空调静音")
    assert "开着" in rendered.speech
    assert "mute AC" not in rendered.speech


@pytest.mark.parametrize("text", ["别把空调静音", "打开还是关闭空调静音"])
def test_negated_and_ambiguous_hvac_silent_are_blocked(text: str) -> None:
    assert hvac_silent_candidate(text) is None
    assert local_action_candidate(text) is None
    assert decide_route(text).next_action == "clarify"


async def test_global_silent_hvac_voice_toggles_roommind_switch(hass) -> None:
    calls: list[tuple[str, list[str]]] = []
    entity = er.async_get(hass).async_get_or_create(
        "switch",
        "roommind",
        "roommind_silent_hvac",
        suggested_object_id="roommind_silent_hvac",
    )
    hass.states.async_set(entity.entity_id, "off", {"friendly_name": "静音暖通控制"})
    exposed_entities.async_expose_entity(
        hass, "conversation", entity.entity_id, should_expose=True
    )

    async def handle_turn_on(call):
        calls.append(("turn_on", list(call.data["entity_id"])))

    async def handle_turn_off(call):
        calls.append(("turn_off", list(call.data["entity_id"])))

    hass.services.async_register("switch", "turn_on", handle_turn_on)
    hass.services.async_register("switch", "turn_off", handle_turn_off)

    on_res = await async_try_execute_local_capability(
        hass, "把全屋空调提示音关了", decide_route("把全屋空调提示音关了")
    )
    assert on_res is not None
    assert on_res.status == "executed"
    assert "开启" in on_res.speech

    off_res = await async_try_execute_local_capability(
        hass, "关闭空调静音", decide_route("关闭空调静音")
    )
    assert off_res is not None
    assert off_res.status == "executed"
    assert "关闭" in off_res.speech

    assert calls == [
        ("turn_on", [entity.entity_id]),
        ("turn_off", [entity.entity_id]),
    ]


async def test_room_beep_policy_select_routes_to_room_device_select(hass) -> None:
    calls: list[tuple[list[str], str]] = []
    area1 = ar.async_get(hass).async_create("卧室")
    area2 = ar.async_get(hass).async_create("卧室 2")
    entry = MockConfigEntry(domain="tcl_udp_ac", entry_id="test_entry")
    entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    d1 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("tcl_udp_ac", "2743138")},
        name="卧室空调",
    )
    d2 = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("tcl_udp_ac", "45816970")},
        name="卧室2空调",
    )
    dev_reg.async_update_device(d1.id, area_id=area1.id)
    dev_reg.async_update_device(d2.id, area_id=area2.id)

    s1 = ent_reg.async_get_or_create(
        "select",
        "tcl_udp_ac",
        "2743138_beep_policy",
        device_id=d1.id,
        translation_key="beep_policy",
        suggested_object_id="wo_shi_beep_policy",
    )
    s2 = ent_reg.async_get_or_create(
        "select",
        "tcl_udp_ac",
        "45816970_beep_policy",
        device_id=d2.id,
        translation_key="beep_policy",
        suggested_object_id="wo_shi_2_beep_policy",
    )
    options = ["always_on", "silent_automations", "always_silent"]
    hass.states.async_set(s1.entity_id, "always_on", {"options": options})
    hass.states.async_set(s2.entity_id, "always_on", {"options": options})

    async def handle_select(call):
        calls.append((list(call.data["entity_id"]), call.data["option"]))

    hass.services.async_register("select", "select_option", handle_select)

    r1 = await async_try_execute_local_capability(
        hass,
        "把卧室空调设为自动化静音",
        decide_route("把卧室空调设为自动化静音"),
    )
    assert r1 is not None
    assert r1.status == "executed"

    r2 = await async_try_execute_local_capability(
        hass,
        "把卧室 2 空调提示音打开",
        decide_route("把卧室 2 空调提示音打开"),
    )
    assert r2 is not None
    assert r2.status == "executed"

    r3 = await async_try_execute_local_capability(
        hass,
        "把卧室空调静音",
        decide_route("把卧室空调静音"),
    )
    assert r3 is not None
    assert r3.status == "executed"

    assert calls == [
        ([s1.entity_id], "silent_automations"),
        ([s2.entity_id], "always_on"),
        ([s1.entity_id], "always_silent"),
    ]
