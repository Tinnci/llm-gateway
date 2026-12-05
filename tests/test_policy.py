"""Tests for search and tool policy."""

from __future__ import annotations

from dataclasses import replace

import pytest
from homeassistant.helpers import llm

from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.conversation import _filter_visible_tools
from custom_components.llm_gateway.policy import (
    effective_allowed_tools,
    should_allow_search,
    should_force_search_in_voice_path,
    validate_tool_call,
)


def test_search_policy_gating():
    assert not should_allow_search("查一下今天空气质量")
    assert should_allow_search("帮我网上查一下今天的天气")
    assert should_allow_search("上海静安附近最近的麦当劳在哪里？")
    assert not should_allow_search("附近最近的麦当劳在哪里？")
    assert should_allow_search("这个设备错误码是什么意思")
    assert not should_allow_search("关关雎鸠，在河之洲，这句话是出自哪里？")
    assert not should_allow_search("今天天气。")
    assert not should_allow_search("空气质量怎么样？")
    assert not should_allow_search("打开卧室灯")
    assert not should_allow_search("把它调暗一点")


def test_search_policy_only_forces_voice_path_for_current_or_explicit_search():
    assert not should_force_search_in_voice_path("查一下今天空气质量")
    assert should_force_search_in_voice_path("帮我网上查一下今天的天气")
    assert should_force_search_in_voice_path("上海静安附近最近的麦当劳在哪里？")
    assert not should_force_search_in_voice_path("附近最近的麦当劳在哪里？")
    assert should_force_search_in_voice_path("这个设备错误码是什么意思")
    assert not should_force_search_in_voice_path("今天天气。")
    assert not should_force_search_in_voice_path("天气怎么样？")
    assert not should_force_search_in_voice_path("明天的天气怎么样？")
    assert not should_force_search_in_voice_path("What is the weather tomorrow?")
    assert not should_force_search_in_voice_path("What is the weather? Not today.")
    assert not should_force_search_in_voice_path(
        "关关雎鸠，在河之洲，这句话是出自哪里？"
    )
    assert not should_force_search_in_voice_path("打开卧室灯")


def test_high_risk_tool_requires_confirmation():
    call = llm.ToolInput(
        id="1",
        tool_name="HassTurnOn",
        tool_args={"domain": "lock", "name": "前门门锁"},
    )
    decision = validate_tool_call(call, "打开前门")
    assert not decision.allowed
    assert decision.reason == "confirmation_required"
    assert "确认" in decision.spoken_prompt


def test_high_risk_tool_allows_confirmed_request():
    call = llm.ToolInput(
        id="1",
        tool_name="HassTurnOn",
        tool_args={"domain": "lock", "name": "前门门锁"},
    )
    decision = validate_tool_call(call, "确认打开前门")
    assert decision.allowed


def test_namespaced_high_risk_tool_still_requires_confirmation():
    call = llm.ToolInput(
        id="namespaced-lock",
        tool_name="intent__HassTurnOn",
        tool_args={"domain": "lock", "name": "前门门锁"},
    )
    decision = validate_tool_call(call, "打开前门")
    assert not decision.allowed
    assert decision.reason == "confirmation_required"
    assert validate_tool_call(call, "确认打开前门").allowed


def test_low_risk_home_action_allowed_when_route_authorizes_tool():
    call = llm.ToolInput(
        id="1",
        tool_name="HassTurnOn",
        tool_args={"domain": "light", "name": "卧室灯"},
    )
    route = replace(decide_route("打开卧室灯"), allowed_tools=("HassTurnOn",))
    assert validate_tool_call(call, "打开卧室灯", route).allowed


def test_deterministic_control_does_not_authorize_duplicate_model_control():
    route = decide_route("打开卧室灯")
    call = llm.ToolInput(
        id="duplicate-control",
        tool_name="HassTurnOn",
        tool_args={"domain": "light", "name": "卧室灯"},
    )
    assert route.allowed_tools == ("local_service_call",)
    assert not validate_tool_call(call, "打开卧室灯", route).allowed


def test_missing_location_blocks_search_with_permission_prompt():
    call = llm.ToolInput(
        id="search-1",
        tool_name="search_web",
        tool_args={"query": "附近 麦当劳"},
        external=True,
    )

    decision = validate_tool_call(call, "附近最近的麦当劳在哪里？")

    assert not decision.allowed
    assert decision.reason == "missing_user_slot"
    assert "位置" in decision.spoken_prompt
    assert "不需要联网搜索" not in decision.spoken_prompt
    assert decision.metadata["task_family"] == "location_dependent_query"
    assert decision.metadata["task_type"] == "nearby_place_query"
    assert decision.metadata["missing_requirements"] == ["location"]
    assert decision.metadata["user_visible_action"] == "ask_location_permission"
    assert decision.metadata["policy_name"] == "external_search_policy"


def test_weather_forecast_missing_location_blocks_as_user_slot_not_confirmation():
    call = llm.ToolInput(
        id="search-weather",
        tool_name="search_web",
        tool_args={"query": "明天 天气"},
        external=True,
    )

    decision = validate_tool_call(call, "明天的天气怎么样？")

    assert not decision.allowed
    assert decision.reason == "missing_user_slot"
    assert "哪个地方" in decision.spoken_prompt
    assert decision.metadata["blocked_reason"] == "missing_user_slot"
    assert decision.metadata["task_type"] == "weather_forecast_query"


def test_explicit_location_search_is_allowed():
    call = llm.ToolInput(
        id="search-1",
        tool_name="search_web",
        tool_args={"query": "上海静安 麦当劳"},
        external=True,
    )

    assert validate_tool_call(call, "上海静安附近最近的麦当劳在哪里？").allowed


def test_tool_policy_uses_committed_route_decision() -> None:
    call = llm.ToolInput(
        id="search-committed",
        tool_name="search_web",
        tool_args={"query": "附近 麦当劳"},
        external=True,
    )
    committed = replace(
        decide_route("上海静安附近最近的麦当劳在哪里？"),
        missing_requirements=("location",),
    )

    decision = validate_tool_call(
        call,
        "上海静安附近最近的麦当劳在哪里？",
        committed,
    )

    assert decision.reason == "missing_user_slot"


def test_search_uses_committed_tools_for_followup_without_search_keywords():
    route = replace(
        decide_route("上海静安附近最近的麦当劳在哪里？"),
        task_family="stable_knowledge",
    )
    call = llm.ToolInput(
        id="search-followup",
        tool_name="search_web",
        tool_args={"query": "上海静安 麦当劳 营业时间"},
        external=True,
    )

    assert should_allow_search("那它几点营业？", route)
    assert should_force_search_in_voice_path("那它几点营业？", route)
    assert validate_tool_call(call, "那它几点营业？", route).allowed


def test_search_keywords_preserve_committed_local_tool_scope():
    route = decide_route("打开卧室灯")
    assert not should_allow_search("网上搜索最新价格", route)
    assert not should_force_search_in_voice_path("网上搜索最新价格", route)


@pytest.mark.parametrize("name", ["HassTurnOn", "intent__HassTurnOn"])
def test_read_only_route_cannot_execute_a_model_proposed_action(name):
    route = decide_route("卧室温度现在多少？")
    call = llm.ToolInput(
        id="unadvertised-action",
        tool_name=name,
        tool_args={"domain": "light", "name": "卧室灯"},
    )
    assert route.allowed_tools == ("GetLiveContext",)
    decision = validate_tool_call(call, "卧室温度现在多少？", route)
    assert not decision.allowed
    assert decision.reason == "tool_not_allowed"


def test_confirmation_cannot_expand_the_committed_tool_scope():
    route = decide_route("卧室温度现在多少？")
    call = llm.ToolInput(
        id="out-of-scope-lock",
        tool_name="intent__HassTurnOn",
        tool_args={"domain": "lock", "name": "前门门锁"},
    )
    assert not validate_tool_call(call, "确认打开前门", route).allowed


@pytest.mark.parametrize("name", ["GetLiveContext", "homeassistant__GetLiveContext"])
def test_read_only_route_keeps_its_authorized_read_tool(name):
    route = decide_route("卧室温度现在多少？")
    call = llm.ToolInput(id="authorized-read", tool_name=name, tool_args={})
    assert validate_tool_call(call, "卧室温度现在多少？", route).allowed


def test_other_namespaces_cannot_borrow_an_authorized_suffix():
    route = decide_route("卧室温度现在多少？")
    call = llm.ToolInput(
        id="other-namespace", tool_name="thirdparty__GetLiveContext", tool_args={}
    )
    assert not validate_tool_call(call, "卧室温度现在多少？", route).allowed


def test_roommind_control_exposed_and_allowed_for_climate_llm_turn():
    """Live bug regression (2026-11-30 07:05): roommind_control must not be blocked when exposed."""
    user_text = "卧室有点太热了，帮我调一下自动温控"
    route = replace(
        decide_route(user_text),
        task_family="home_control",
        requires_llm=True,
        allowed_tools=("HassTurnOn", "HassTurnOff", "HassCallService", "GetLiveContext"),
    )
    all_tools = [
        {"type": "function", "function": {"name": name}}
        for name in (
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
            "GetLiveContext",
            "roommind_get_status",
            "roommind_control",
            "todo_get_items",
            "todo_add_item",
            "timer_control",
            "household_announce",
            "household_mode_set",
            "render_ui_card",
        )
    ]
    visible = _filter_visible_tools(all_tools, route, user_text=user_text)
    visible_names = {t["function"]["name"] for t in visible}
    assert "roommind_control" in visible_names
    assert "roommind_get_status" in visible_names
    # Unrelated coeffect tools are NOT dumped onto climate/home_control turns.
    assert not ({"todo_get_items", "todo_add_item", "timer_control", "household_announce"} & visible_names)

    # Every visible tool must be allowed by validate_tool_call (policy alignment).
    for name in visible_names:
        call = llm.ToolInput(id=f"c-{name}", tool_name=name, tool_args={"area": "卧室"})
        decision = validate_tool_call(call, user_text, route)
        assert decision.allowed, f"Visible tool {name} was rejected: {decision.reason}"


def test_plain_home_state_and_control_exclude_unrelated_coeffect_tools():
    all_tools = [
        {"type": "function", "function": {"name": name}}
        for name in (
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
            "GetLiveContext",
            "roommind_get_status",
            "roommind_control",
            "todo_get_items",
            "todo_add_item",
            "timer_control",
            "household_announce",
            "household_mode_set",
            "render_ui_card",
        )
    ]
    light_state_text = "客厅灯开着吗？"
    light_state_route = decide_route(light_state_text)
    visible_state = {
        t["function"]["name"]
        for t in _filter_visible_tools(all_tools, light_state_route, user_text=light_state_text)
    }
    assert visible_state == {"GetLiveContext"}

    light_ctrl_text = "把卧室灯调暗一点"
    light_ctrl_route = replace(
        decide_route(light_ctrl_text),
        task_family="home_control",
        allowed_tools=("HassTurnOn", "HassTurnOff", "HassCallService"),
    )
    visible_ctrl = {
        t["function"]["name"]
        for t in _filter_visible_tools(all_tools, light_ctrl_route, user_text=light_ctrl_text)
    }
    assert visible_ctrl == {"HassTurnOn", "HassTurnOff", "HassCallService"}
    assert effective_allowed_tools(light_ctrl_route, user_text=light_ctrl_text) == {
        "HassTurnOn",
        "HassTurnOff",
        "HassCallService",
    }
