"""Tests for the conversation entity and its helpers."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.components import conversation
from homeassistant.components.homeassistant import exposed_entities
from homeassistant.const import ATTR_ENTITY_ID, CONF_LLM_HASS_API
from homeassistant.core import Context, SupportsResponse
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from custom_components.llm_gateway import conversation as conv_mod
from custom_components.llm_gateway.api import LLMGatewayConnectionError
from custom_components.llm_gateway.const import (
    CONF_DIAGNOSTIC_TRACES,
    CONF_PROVIDER_PROFILES,
    CONF_SEARCH_ENABLED,
    CONF_TAVILY_API_KEY,
    CONF_TRACE_INCLUDE_RAW_MESSAGES,
    DEEP_TASK_ACK_SPEECH,
    DEFAULT_BASE_URL,
    GATEWAY_ERROR_SPEECH,
)
from custom_components.llm_gateway.conversation import (
    LIVE_CONTEXT_TOOL_NAME,
    VOICE_RESPONSE_CONTRACT,
    _async_grounding_for_turn,
    _content_to_messages,
    _duplicate_tool_reason,
    _extra_body_from_options,
    _is_action_tool,
    _normalize_tool_args,
    _parse_tool_calls,
    _record_tool_calls,
    _tool_choice_for_turn,
    _tool_events_from_content,
)
from custom_components.llm_gateway.runtime import TurnController

MODELS_URL = f"{DEFAULT_BASE_URL}/models"
CHAT_URL = f"{DEFAULT_BASE_URL}/chat/completions"
FALLBACK_BASE_URL = "https://fallback.test/v1"
FALLBACK_CHAT_URL = f"{FALLBACK_BASE_URL}/chat/completions"
STATIC_CONTEXT = (
    "Static Context: An overview of the areas and the devices in this smart "
    "home:\n"
    "- names: Homepod mini\n"
    "  domain: media_player\n"
    "  areas: 客厅\n"
    "- names: 客厅灯\n"
    "  domain: light\n"
    "  areas: 客厅\n"
    "- names: Yeelight 显示器挂灯 灯\n"
    "  domain: light\n"
    "  areas: 卧室\n"
    "- names: 卧室空调\n"
    "  domain: climate\n"
    "  areas: 卧室\n"
    "- names: 静安天气 PM2.5\n"
    "  domain: sensor\n"
)
LIVE_CONTEXT_RESULT = {
    "success": True,
    "result": (
        "Live Context: An overview of the areas and the devices in this smart "
        "home:\n"
        "- names: zM1_AD46 温度\n"
        "  domain: sensor\n"
        "  state: '25.5'\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: °C\n"
        "- names: zM1_AD46 湿度\n"
        "  domain: sensor\n"
        "  state: '80.2'\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: %\n"
    ),
}


def _last_post_json(aioclient_mock, url: str) -> dict:
    for method, request_url, data, _headers in reversed(aioclient_mock.mock_calls):
        if method == "POST" and str(request_url) == url:
            assert isinstance(data, dict)
            return data
    raise AssertionError(f"No POST payload captured for {url}")


def _set_weather_jingan(hass) -> None:
    hass.states.async_set(
        "weather.jingan",
        "partlycloudy",
        {
            "friendly_name": "静安天气 静安",
            "temperature": 26.7,
            "temperature_unit": "°C",
            "humidity": 85,
            "wind_bearing": "西风",
            "wind_speed": 1.0,
            "wind_speed_unit": "km/h",
            "visibility": 8.0,
            "visibility_unit": "km",
            "condition_desc": "多云",
            "forecast_minutely": "未来2小时不会下雨",
            "forecast_keypoint": "有降水，带雨伞，短期外出可收起雨伞。",
            "supported_features": 3,
        },
    )


async def _setup_agent(hass, mock_config_entry, options=None) -> str:
    mock_config_entry.add_to_hass(hass)
    if options:
        hass.config_entries.async_update_entry(
            mock_config_entry,
            options={**mock_config_entry.options, **options},
        )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    return entities[0].entity_id


def test_content_to_messages_roundtrip():
    content = [
        conversation.SystemContent(content="sys"),
        conversation.UserContent(content="hi"),
        conversation.AssistantContent(agent_id="a", content="ok"),
        conversation.ToolResultContent(
            agent_id="a",
            tool_call_id="42",
            tool_name="t",
            result=llm.ToolResult(data={"ok": True}),
        ),
    ]
    messages = _content_to_messages(content)
    assert messages[0] == {"role": "system", "content": "sys"}
    assert messages[1] == {"role": "user", "content": "hi"}
    assert messages[2] == {"role": "assistant", "content": "ok"}
    assert messages[3]["role"] == "tool"
    assert messages[3]["tool_call_id"] == "42"


def test_content_to_messages_tool_calls():
    content = [
        conversation.AssistantContent(
            agent_id="a",
            content=None,
            tool_calls=[
                llm.ToolInput(id="1", tool_name="turn_on", tool_args={"area": "客厅"})
            ],
        ),
    ]
    messages = _content_to_messages(content)
    assert messages[0]["tool_calls"][0]["function"]["name"] == "turn_on"
    assert "客厅" in messages[0]["tool_calls"][0]["function"]["arguments"]


def test_parse_tool_calls():
    calls = _parse_tool_calls(
        [{"id": "1", "function": {"name": "t", "arguments": '{"a": 1}'}}]
    )
    assert calls[0].id == "1"
    assert calls[0].tool_name == "t"
    assert calls[0].tool_args == {"a": 1}
    assert _parse_tool_calls(None) == []


def test_parse_tool_calls_bad_args_generates_id():
    calls = _parse_tool_calls([{"function": {"name": "t", "arguments": "not-json"}}])
    assert calls[0].tool_args == {}
    assert calls[0].id  # an id was generated


def test_normalize_live_context_args_removes_tool_name_as_entity_name():
    assert _normalize_tool_args(
        LIVE_CONTEXT_TOOL_NAME,
        {"name": LIVE_CONTEXT_TOOL_NAME, "area": "静安"},
    ) == {"area": "静安"}


def test_normalize_live_context_area_entity_hint_to_name():
    assert _normalize_tool_args(
        LIVE_CONTEXT_TOOL_NAME,
        {"area": "静安天气 PM2.5"},
    ) == {"name": "静安天气 PM2.5"}


def test_normalize_live_context_generic_metric_name_is_not_exact_entity():
    assert _normalize_tool_args(
        LIVE_CONTEXT_TOOL_NAME,
        {"domain": ["sensor"], "name": "PM2.5"},
    ) == {"domain": ["sensor"]}


def test_normalize_live_context_weather_prefix_name_is_not_exact_entity():
    assert _normalize_tool_args(
        LIVE_CONTEXT_TOOL_NAME,
        {"domain": "sensor", "name": "静安天气"},
    ) == {"domain": "sensor"}


def test_normalize_live_context_external_area_hint_for_weather_query():
    assert _normalize_tool_args(
        LIVE_CONTEXT_TOOL_NAME,
        {"domain": "sensor", "area": "静安"},
        user_text="查一下今天空气质量",
    ) == {"domain": "sensor"}


def test_normalize_live_context_keeps_home_area_for_weather_query():
    assert _normalize_tool_args(
        LIVE_CONTEXT_TOOL_NAME,
        {"domain": "sensor", "area": "卧室"},
        user_text="查一下卧室空气质量",
    ) == {"domain": "sensor", "area": "卧室"}


def test_turn_controller_marks_previous_turn_stale():
    controller = TurnController()

    first = controller.start("turn-1")
    second = controller.start("turn-2")

    assert first.cancelled_turn_id == ""
    assert second.cancelled_turn_id == "turn-1"
    assert second.cancel_reason == "superseded_by_new_turn"
    assert not controller.is_current(first.token)
    assert controller.is_current(second.token)
    assert controller.stale_attrs(first.token)["superseded_by"] == "turn-2"

    controller.finish(second.token)
    assert not controller.is_current(second.token)


def test_tool_events_are_limited_to_current_turn():
    content = [
        conversation.UserContent(content="今天天气。"),
        conversation.AssistantContent(
            agent_id="a",
            content=None,
            tool_calls=[
                llm.ToolInput(
                    id="old-live",
                    tool_name=LIVE_CONTEXT_TOOL_NAME,
                    tool_args={},
                )
            ],
        ),
        conversation.ToolResultContent(
            agent_id="a",
            tool_call_id="old-live",
            tool_name=LIVE_CONTEXT_TOOL_NAME,
            result=llm.ToolResult(data={"error": "old failure"}, error=True),
        ),
        conversation.UserContent(content="你能看到哪些设备？"),
        conversation.AssistantContent(agent_id="a", content="我能看到设备。"),
    ]

    assert _tool_events_from_content(content, "你能看到哪些设备？") == []


def test_action_tool_detection():
    assert _is_action_tool("HassTurnOn")
    assert _is_action_tool("HassLightSet")
    assert _is_action_tool("intent__HassTurnOn")
    assert not _is_action_tool("GetLiveContext")
    assert not _is_action_tool("homeassistant__GetLiveContext")


def test_namespaced_live_context_preserves_actual_ha_tool_name():
    name = "homeassistant__GetLiveContext"
    tools = [{"type": "function", "function": {"name": name}}]
    assert _tool_choice_for_turn(
        "卧室温度是多少", tools, force_tool_call=False, force_live_context=True
    ) == {"type": "function", "function": {"name": name}}
    assert _normalize_tool_args(name, {"area": "空气质量"}) == {}
    calls = [llm.ToolInput(id="namespaced", tool_name=name, tool_args={})]
    counts = {}
    _record_tool_calls(calls, counts)
    assert _duplicate_tool_reason(calls[0], counts) == "duplicate_live_context"


def test_duplicate_tool_guard_suppresses_live_context_once_recorded():
    counts = {}
    call = llm.ToolInput(
        id="live-1",
        tool_name=LIVE_CONTEXT_TOOL_NAME,
        tool_args={},
    )

    assert _duplicate_tool_reason(call, counts) is None
    _record_tool_calls([call], counts)

    assert _duplicate_tool_reason(call, counts) == "duplicate_live_context"


def test_tool_choice_for_turn_does_not_force_search_for_stable_source_questions():
    tools = [{"type": "function", "function": {"name": "search_web"}}]
    assert (
        _tool_choice_for_turn(
            "关关雎鸠，在河之洲，这句话是出自哪里？",
            tools,
            force_tool_call=False,
        )
        is None
    )


def test_tool_choice_for_turn_forces_search_for_current_questions():
    tools = [{"type": "function", "function": {"name": "search_web"}}]
    assert _tool_choice_for_turn(
        "查一下 Home Assistant 最新语音更新",
        tools,
        force_tool_call=False,
    ) == {"type": "function", "function": {"name": "search_web"}}


def test_tool_choice_for_turn_does_not_force_search_for_weather_local_state():
    tools = [{"type": "function", "function": {"name": "search_web"}}]
    assert (
        _tool_choice_for_turn(
            "今天天气。",
            tools,
            force_tool_call=False,
        )
        is None
    )


def test_tool_choice_for_bare_lookup_weather_forces_live_context_not_search():
    tools = [
        {"type": "function", "function": {"name": LIVE_CONTEXT_TOOL_NAME}},
        {"type": "function", "function": {"name": "search_web"}},
    ]

    assert _tool_choice_for_turn(
        "查一下今天空气质量",
        tools,
        force_tool_call=False,
        force_live_context=True,
    ) == {"type": "function", "function": {"name": LIVE_CONTEXT_TOOL_NAME}}


def test_tool_choice_for_home_state_forces_live_context_when_requested():
    tools = [
        {"type": "function", "function": {"name": LIVE_CONTEXT_TOOL_NAME}},
        {"type": "function", "function": {"name": "search_web"}},
    ]

    assert _tool_choice_for_turn(
        "卧室温度是多少",
        tools,
        force_tool_call=False,
        force_live_context=True,
    ) == {"type": "function", "function": {"name": LIVE_CONTEXT_TOOL_NAME}}


def test_tool_choice_for_turn_forces_live_context_for_weather_when_available():
    tools = [
        {"type": "function", "function": {"name": LIVE_CONTEXT_TOOL_NAME}},
        {"type": "function", "function": {"name": "search_web"}},
    ]

    assert _tool_choice_for_turn(
        "今天天气。",
        tools,
        force_tool_call=False,
        force_live_context=True,
    ) == {"type": "function", "function": {"name": LIVE_CONTEXT_TOOL_NAME}}


def test_tool_choice_for_turn_preserves_action_retry():
    assert _tool_choice_for_turn("打开灯", [], force_tool_call=True) == "required"


async def test_async_grounding_for_turn_uses_cheap_canonical_evidence():
    content = [
        conversation.ToolResultContent(
            agent_id="a",
            tool_call_id="search-1",
            tool_name="search_web",
            result=llm.ToolResult(
                data={
                    "source_candidates": ["诗经", "关雎"],
                    "results": [
                        {
                            "title": "关雎原文翻译",
                            "content": "《关雎》是《诗经·周南》第一篇。",
                        }
                    ],
                }
            ),
        )
    ]
    runtime = SimpleNamespace(
        session=object(),
        client=object(),
        provider_selector=None,
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as verify:
        grounding = await _async_grounding_for_turn(
            runtime,
            {},
            "关关雎鸠，在河之洲，这句话是出自哪里？",
            "这句诗出自《诗经·关关》。",
            content,
        )

    verify.assert_not_called()
    assert grounding.status == "repaired"
    assert grounding.text == "这句诗出自《诗经·周南·关雎》。"
    assert grounding.confidence == 0.92
    assert grounding.verifier["mode"] == "cheap_evidence"


async def test_async_grounding_for_turn_ignores_non_source_turns():
    grounding = await _async_grounding_for_turn(
        SimpleNamespace(),
        {},
        "打开灯",
        "这句诗出自《诗经·关关》。",
        [],
    )
    assert grounding.status == "not_required"
    assert grounding.text == "这句诗出自《诗经·关关》。"


async def test_async_grounding_for_turn_does_not_call_deep_verifier_without_evidence():
    content = [
        conversation.ToolResultContent(
            agent_id="a",
            tool_call_id="search-1",
            tool_name="search_web",
            result=llm.ToolResult(
                data={
                    "source_candidates": ["已凉", "诗经", "禽经", "关雎"],
                    "results": [],
                }
            ),
        )
    ]
    runtime = SimpleNamespace(session=object(), client=object(), provider_selector=None)

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=LLMGatewayConnectionError("timeout"),
    ) as verify:
        grounding = await _async_grounding_for_turn(
            runtime,
            {},
            "关关雎鸠，在河之洲，这句话是出自哪里？",
            "这句诗出自《诗经·周南·关关》。",
            content,
        )

    verify.assert_not_called()
    assert grounding.status == "no_evidence"
    assert grounding.text == "这句诗出自《诗经·周南·关关》。"


def test_extra_body_from_options():
    assert _extra_body_from_options({}) is None
    assert _extra_body_from_options({"extra_body": "[]"}) is None
    assert _extra_body_from_options({"extra_body": '{"reasoning_budget": 1}'}) == {
        "reasoning_budget": 1
    }


async def test_converse_plain(hass, aioclient_mock, mock_config_entry):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(
        CHAT_URL,
        json={
            "choices": [
                {"message": {"role": "assistant", "content": "你好，有什么可以帮您？"}}
            ]
        },
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    result = await conversation.async_converse(
        hass, "你好", None, Context(), agent_id=agent_id
    )
    assert result.response.speech["plain"]["speech"] == "你好，有什么可以帮您？"
    request_json = _last_post_json(aioclient_mock, CHAT_URL)
    assert any(
        message["role"] == "system" and message["content"] == VOICE_RESPONSE_CONTRACT
        for message in request_json["messages"]
    )


async def test_converse_records_search_feedback_trace(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(
        CHAT_URL,
        json={"choices": [{"message": {"role": "assistant", "content": "有更新。"}}]},
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    result = await conversation.async_converse(
        hass,
        "查一下 Home Assistant 最新语音更新",
        None,
        Context(),
        agent_id=agent_id,
    )

    assert result.response.speech["plain"]["speech"] == "有更新。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert [event["earcon_name"] for event in trace["earcons"]] == ["captured"]
    assert not any(
        event["state"] == "searching" for event in trace["display_status"]["events"]
    )
    assert trace["display_status"]["latest"]["state"] == "done"
    assert not trace["first_response_audio"].get("scheduled", False)


async def test_device_inventory_query_uses_static_context_renderer(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    async def provide_static_context(
        self,
        *_args: object,
        **_kwargs: object,
    ) -> None:
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_static_context,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass, "你能看到哪些设备？", None, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert "我能看到这些设备" in speech
    assert "客厅灯" in speech
    assert "卧室空调" in speech
    assert "没有权限" not in speech
    assert "已暴露给助手" not in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["first_response_decision"]["task_type"] == "device_inventory_query"
    assert trace["first_response_audio"].get("scheduled") is not True
    assert trace["first_response_audio"]["suppressed_reason"] == "fast_static_query"
    assert not trace["tools"]
    assert trace["route"]["kind"] == "local_static_context"
    render_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_inventory_render"
    )
    assert render_span["attrs"]["llm_used"] is False
    assert render_span["attrs"]["tools_used"] == []
    assert render_span["attrs"]["entity_count"] >= 5


async def test_nearby_place_query_without_location_asks_permission_locally(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "我想知道附近最近的麦当劳在哪里？",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert speech == "我需要知道你的位置才能查附近地点。要使用当前位置吗？"
    assert "不需要联网搜索" not in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_clarify"
    assert trace["route_decision"]["task_family"] == "location_dependent_query"
    assert trace["route_decision"]["task_type"] == "nearby_place_query"
    assert trace["route_decision"]["missing_requirements"] == ["location"]
    assert trace["first_response_decision"]["task_type"] == "nearby_place_query"
    assert trace["first_response_audio"].get("scheduled") is not True
    assert trace["first_response_audio"]["suppressed_reason"] == "missing_location"
    assert not trace["tools"]
    loop_selected = next(
        span for span in trace["timeline_spans"] if span["stage"] == "loop_selected"
    )
    assert loop_selected["attrs"]["loop"] == "clarification_dialogue"
    loop_completed = next(
        span for span in trace["timeline_spans"] if span["stage"] == "loop_completed"
    )
    assert loop_completed["attrs"]["loop"] == "clarification_dialogue"
    assert loop_completed["attrs"]["outcome"] == "clarify"
    clarify_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_route_clarify"
    )
    assert clarify_span["attrs"]["llm_used"] is False


async def test_literary_stable_fact_answers_locally_without_model(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass, "张若虚有什么样的诗？", None, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert "《春江花月夜》" in speech
    assert "存世作品很少" in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_stable_fact"
    assert trace["first_response_decision"]["reason"] == "local_stable_knowledge"
    assert not trace["tools"]


async def test_unknown_query_uses_fast_llm_generalization_before_clarify(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    async def fake_completion(**kwargs: object):
        return SimpleNamespace(
            message={
                "role": "assistant",
                "content": "我没理解这句话，可以换个说法吗？",
            },
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ) as completion:
        result = await conversation.async_converse(
            hass, "咕噜咕噜", None, Context(), agent_id=agent_id
        )

    completion.assert_called_once()
    speech = result.response.speech["plain"]["speech"]
    assert speech == "我没理解这句话，可以换个说法吗？"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "fast"
    assert trace["route_decision"]["task_family"] == "unknown_or_ambiguous"
    assert trace["route_decision"]["metadata"]["planner"] == "llm_route_generalization"
    assert trace["first_response_decision"]["cue"] == "none"
    assert not trace["tools"]


async def test_ambiguous_person_entity_asks_clarification_without_model(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "Do you know who is Virginia Hope?",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert "Virginia Hope" in speech
    assert "Virginia Woolf" in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_clarify"
    assert trace["route_decision"]["task_family"] == "stable_knowledge"
    assert trace["route_decision"]["task_type"] == "ambiguous_entity_query"
    assert trace["route_decision"]["metadata"]["answerability"] == "ambiguous_entity"
    assert trace["route_decision"]["metadata"]["entity_resolution"]["ambiguous"] is True
    resolution_span = next(
        span for span in trace["timeline_spans"] if span["stage"] == "resolution_kernel"
    )
    assert resolution_span["attrs"]["frame_type"] == "knowledge_query"
    assert resolution_span["attrs"]["referents"][0]["kind"] == "person"
    assert resolution_span["attrs"]["commitment"]["state"] == "targeted_clarify"
    assert trace["first_response_audio"].get("scheduled") is not True
    assert not trace["tools"]


async def test_new_person_task_suspends_weather_dialogue_frame_without_prompt_leak(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        first = await conversation.async_converse(
            hass,
            "明天的天气怎么样？",
            "conv-frame-stack",
            Context(),
            agent_id=agent_id,
        )
        second = await conversation.async_converse(
            hass,
            "Do you know who is Virginia Hope?",
            "conv-frame-stack",
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert "哪个地方" in first.response.speech["plain"]["speech"]
    assert first.continue_conversation is True
    second_speech = second.response.speech["plain"]["speech"]
    assert "Virginia Hope" in second_speech
    assert "Virginia Woolf" in second_speech
    assert second.continue_conversation is True
    assert "哪个地方" not in second_speech

    records = mock_config_entry.runtime_data.trace_store.snapshot()["records"]
    second_trace = records[0]
    assert second_trace["route_decision"]["task_type"] == "ambiguous_entity_query"
    pending_span = next(
        span
        for span in second_trace["timeline_spans"]
        if span["stage"] == "pending_state_resolver"
    )
    assert pending_span["attrs"]["dialogue_relation"] == "new_task"
    assert pending_span["attrs"]["suspended_frame"]["frame_type"] == "weather_forecast"
    assert pending_span["attrs"]["suspended_frame"]["status"] == "suspended"
    assert pending_span["attrs"]["interaction_state"] == "suspended"
    assert pending_span["attrs"]["prompt"] == "已取消上一操作。"
    assert pending_span["attrs"]["dialogue_frame_stack"]["active_frames"] == []
    suspended_display = next(
        event
        for event in second_trace["display_status"]["events"]
        if event["short_text"] == "已取消上一操作，正在处理新请求。"
    )
    assert suspended_display["state"] == "continuing"

    clarify_span = next(
        span
        for span in second_trace["timeline_spans"]
        if span["stage"] == "local_route_clarify"
    )
    assert "Virginia Hope" in clarify_span["attrs"]["user_visible_prompt"]
    assert "哪个地方" not in clarify_span["attrs"]["user_visible_prompt"]


async def test_weather_metric_suspends_device_dialogue_frame_with_visible_notice(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    _set_weather_jingan(hass)
    hass.states.async_set("light.desk", "off", {"friendly_name": "书桌灯"})
    hass.states.async_set("light.monitor", "off", {"friendly_name": "显示器挂灯"})
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        first = await conversation.async_converse(
            hass,
            "关闭灯。",
            "conv-device-weather",
            Context(),
            agent_id=agent_id,
        )
        second = await conversation.async_converse(
            hass,
            "外面的风速是多少？",
            "conv-device-weather",
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert "几个灯" in first.response.speech["plain"]["speech"]
    assert second.response.speech["plain"]["speech"] == "静安现在西风，风速 1 km/h。"

    records = mock_config_entry.runtime_data.trace_store.snapshot()["records"]
    second_trace = records[0]
    pending_span = next(
        span
        for span in second_trace["timeline_spans"]
        if span["stage"] == "pending_state_resolver"
    )
    assert pending_span["attrs"]["dialogue_relation"] == "new_task"
    assert pending_span["attrs"]["suspended_frame"]["frame_type"] == "home_control"
    assert pending_span["attrs"]["suspended_frame"]["status"] == "suspended"
    assert pending_span["attrs"]["interaction_state"] == "suspended"
    assert pending_span["attrs"]["prompt"] == "已取消上一操作。"
    suspended_display = next(
        event
        for event in second_trace["display_status"]["events"]
        if event["short_text"] == "已取消上一操作，正在处理新请求。"
    )
    assert suspended_display["state"] == "continuing"
    assert [item["earcon_name"] for item in second_trace["earcons"]] == ["captured"]


async def test_ambiguous_device_reference_keeps_display_clarifying(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set(
        "light.devcea_1055",
        "off",
        {"friendly_name": "宜家麦希瑟E27 1055lm智能球泡灯 灯"},
    )
    hass.states.async_set(
        "light.monitor",
        "off",
        {"friendly_name": "Yeelight 显示器挂灯 灯"},
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "打开 1,055 00 的那个灯。",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert "1055lm" in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["display_status"]["latest"]["state"] == "clarifying"
    execute_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_capability_execute"
    )
    frame = execute_span["attrs"]["action_trace"]["resolution_frame"]
    assert frame["commitment"]["state"] == "targeted_clarify"
    assert execute_span["attrs"]["action_trace"]["top_candidate"]["id"] == (
        "light.devcea_1055"
    )
    assert execute_span["attrs"]["action_trace"]["candidate_scores"][0]["id"] == (
        "light.devcea_1055"
    )


async def test_local_device_clarification_confirmation_uses_dialogue_frame_stack(
    hass, aioclient_mock, mock_config_entry
):
    calls: list[dict] = []

    async def turn_on(call):
        calls.append(dict(call.data))

    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set(
        "light.devcea_1055",
        "off",
        {"friendly_name": "宜家麦希瑟E27 1055lm智能球泡灯 灯"},
    )
    hass.states.async_set(
        "light.monitor",
        "off",
        {"friendly_name": "Yeelight 显示器挂灯 灯"},
    )
    hass.services.async_register("light", "turn_on", turn_on)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        first = await conversation.async_converse(
            hass,
            "打开 1,055 00 的那个灯。",
            "conv-device-frame",
            Context(),
            agent_id=agent_id,
        )
        second = await conversation.async_converse(
            hass,
            "对。",
            "conv-device-frame",
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert "1055lm" in first.response.speech["plain"]["speech"]
    assert second.response.speech["plain"]["speech"] == (
        "已向宜家麦希瑟E27 1055lm智能球泡灯 灯发送打开请求。"
    )
    assert calls == [{ATTR_ENTITY_ID: ["light.devcea_1055"]}]
    records = mock_config_entry.runtime_data.trace_store.snapshot()["records"]
    second_trace = records[0]
    pending_span = next(
        span
        for span in second_trace["timeline_spans"]
        if span["stage"] == "pending_state_resolver"
    )
    assert pending_span["attrs"]["dialogue_relation"] == "slot_fill"
    assert pending_span["attrs"]["slot_updates"]["target_device"]["id"] == (
        "light.devcea_1055"
    )
    assert second_trace["route_decision"]["task_family"] == "home_control"


async def test_climate_control_uses_local_device_resolution(
    hass, aioclient_mock, mock_config_entry
):
    calls: list[dict] = []

    async def turn_on(call):
        calls.append(dict(call.data))

    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set(
        "climate.bedroom_ac",
        "off",
        {"friendly_name": "卧室空调"},
    )
    hass.services.async_register("climate", "turn_on", turn_on)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "打开空调。",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "已向卧室空调发送打开请求。"
    assert calls == [{ATTR_ENTITY_ID: ["climate.bedroom_ac"]}]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_action"
    assert trace["route_decision"]["metadata"]["domain"] == "climate"
    execute_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_capability_execute"
    )
    frame = execute_span["attrs"]["action_trace"]["resolution_frame"]
    assert frame["constraints"]["domain"] == "climate"
    assert frame["commitment"]["state"] == "execute"
    assert execute_span["attrs"]["action_trace"]["top_candidate"]["id"] == (
        "climate.bedroom_ac"
    )


async def test_climate_temperature_setpoint_uses_local_action(
    hass, aioclient_mock, mock_config_entry
):
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set(
        "climate.bedroom_ac",
        "cool",
        {"friendly_name": "卧室空调", "current_temperature": 27.8, "temperature": 25.5},
    )
    hass.services.async_register("climate", "set_temperature", set_temperature)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "把空调的温度调到 16 度。",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "已请求将卧室空调设为16度。"
    assert calls == [{ATTR_ENTITY_ID: ["climate.bedroom_ac"], "temperature": 16.0}]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_action"
    assert trace["route_decision"]["metadata"]["action"] == "climate_set_temperature"
    assert trace["route_decision"]["metadata"]["target_temperature"] == 16.0
    execute_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_capability_execute"
    )
    assert execute_span["attrs"]["candidate"]["target_temperature"] == 16.0
    assert not any(
        span["stage"] == "local_state_render" for span in trace["timeline_spans"]
    )


async def test_device_clarification_retains_the_requested_temperature(
    hass, aioclient_mock, mock_config_entry
):
    calls = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "fast-model"}]})
    for entity_id, name in (
        ("climate.large", "卧室大空调"),
        ("climate.small", "卧室小空调"),
    ):
        hass.states.async_set(entity_id, "cool", {"friendly_name": name})
    agent_id = await _setup_agent(
        hass, mock_config_entry, {CONF_DIAGNOSTIC_TRACES: True}
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=AssertionError("A resolved climate request must remain local"),
    ) as completion:
        first = await conversation.async_converse(
            hass, "把空调的温度调到25.5度", None, Context(), agent_id=agent_id
        )
        assert first.continue_conversation
        assert not calls
        result = await conversation.async_converse(
            hass, "卧室大空调", first.conversation_id, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    assert calls == [{"entity_id": ["climate.large"], "temperature": 25.5}]
    assert "25.5" in result.response.speech["plain"]["speech"]
    assert not result.continue_conversation


@pytest.mark.parametrize("followup", ["卧室2", "次卧"])
async def test_room_target_clarification_keeps_temperature_and_waits_for_room(
    hass, aioclient_mock, mock_config_entry, followup
):
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "fast-model"}]})
    calls = []
    for name in ("卧室", "卧室 2"):
        area = ar.async_get(hass).async_create(name)
        if name == "卧室 2":
            ar.async_get(hass).async_update(area.id, aliases={"次卧"})
        entity = er.async_get(hass).async_get_or_create(
            "climate", "roommind", f"roommind_{area.id}_comfort"
        )
        hass.states.async_set(
            entity.entity_id, "auto", {"friendly_name": name + "舒适目标"}
        )
        exposed_entities.async_expose_entity(
            hass, "conversation", entity.entity_id, should_expose=True
        )

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    agent_id = await _setup_agent(
        hass, mock_config_entry, {CONF_DIAGNOSTIC_TRACES: True}
    )
    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback"
    ) as completion:
        first = await conversation.async_converse(
            hass, "把温度调到25.5度", None, Context(), agent_id=agent_id
        )
        assert "哪个房间" in first.response.speech["plain"]["speech"]
        assert first.continue_conversation
        assert not calls
        ambiguous = await conversation.async_converse(
            hass, "对的", first.conversation_id, Context(), agent_id=agent_id
        )
        assert "哪个房间" in ambiguous.response.speech["plain"]["speech"]
        assert not calls
        await conversation.async_converse(
            hass, followup, first.conversation_id, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    assert calls == [{"entity_id": [entity.entity_id], "temperature": 25.5}]


async def test_unavailable_room_control_does_not_ask_for_clarification(
    hass, aioclient_mock, mock_config_entry
):
    calls = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "fast-model"}]})
    area = ar.async_get(hass).async_create("客厅")
    entity = er.async_get(hass).async_get_or_create(
        "climate", "roommind", f"roommind_{area.id}_comfort"
    )
    hass.states.async_set(entity.entity_id, "unavailable")
    exposed_entities.async_expose_entity(
        hass, "conversation", entity.entity_id, should_expose=True
    )
    agent_id = await _setup_agent(
        hass, mock_config_entry, {CONF_DIAGNOSTIC_TRACES: True}
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback"
    ) as completion:
        result = await conversation.async_converse(
            hass, "把客厅温度调到25度", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == (
        "客厅的舒适温度控制当前不可用。"
    )
    assert not result.continue_conversation
    completion.assert_not_called()
    assert not calls
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["terminal_outcome"] == "error"
    assert not any(
        span["stage"] == "local_route_clarify" for span in trace["timeline_spans"]
    )


async def test_virginia_wolf_routes_to_literary_knowledge_with_entity_correction(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    async def fake_completion(**kwargs: object):
        return SimpleNamespace(
            message={
                "role": "assistant",
                "content": (
                    "Virginia Woolf wrote Mrs Dalloway, To the Lighthouse, "
                    "Orlando, The Waves, and A Room of One’s Own."
                ),
            },
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "Can you tell me more about what Virginia Wolf have written?",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_called_once()
    speech = result.response.speech["plain"]["speech"]
    assert "Virginia Woolf" in speech
    assert "Mrs Dalloway" in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "fast"
    assert trace["route_decision"]["task_family"] == "stable_knowledge"
    assert trace["route_decision"]["task_type"] == "works_by_author_query"
    resolution = trace["route_decision"]["metadata"]["entity_resolution"]
    assert resolution["raw_entity"] == "Virginia Wolf"
    assert resolution["canonical_entity"] == "Virginia Woolf"
    assert resolution["correction_type"] == "spelling"
    schema_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "visible_tool_schema"
    )
    assert "GetLiveContext" not in schema_span["attrs"]["visible_tool_schema"]
    assert not trace["tools"]


@pytest.mark.parametrize("api_enabled", [True, False])
@pytest.mark.parametrize(
    "room_case",
    [("客厅", "那客厅呢？"), ("卧室 2", "那卧室2呢？"), ("小书房", "那小书房呢？")],
)
async def test_room_query_and_followup_use_live_area_sources_without_a_model(
    hass, aioclient_mock, mock_config_entry, api_enabled, room_case
):
    area_name, followup = room_case
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "fast-model"}]})
    for name, temperature in (("卧室", "26.4"), (area_name, "28.9")):
        area = ar.async_get(hass).async_create(name)
        entity = er.async_get(hass).async_get_or_create(
            "sensor", "test", name, original_device_class="temperature"
        )
        er.async_get(hass).async_update_entity(entity.entity_id, area_id=area.id)
        hass.states.async_set(
            entity.entity_id,
            temperature,
            {
                "friendly_name": name + "温度",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        )
        exposed_entities.async_expose_entity(
            hass, "conversation", entity.entity_id, should_expose=True
        )
        ar.async_get(hass).async_update(area.id, temperature_entity_id=entity.entity_id)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist" if api_enabled else None,
            CONF_DIAGNOSTIC_TRACES: True,
        },
    )
    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback"
    ) as completion:
        first = await conversation.async_converse(
            hass, "卧室现在多少度？", None, Context(), agent_id=agent_id
        )
        second = await conversation.async_converse(
            hass, followup, first.conversation_id, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    if api_enabled:
        assert first.response.speech["plain"]["speech"] == "卧室现在 26.4 度。"
        assert second.response.speech["plain"]["speech"] == f"{area_name}现在 28.9 度。"
        trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
        observation = next(
            span
            for span in trace["timeline_spans"]
            if span["stage"] == "local_state_render"
        )
        assert observation["attrs"]["source"] == "ha_area_sensor"
        assert observation["attrs"]["entities"][0]["entity_id"] == entity.entity_id
        assert not trace["tools"]
    else:
        assert "26.4" not in first.response.speech["plain"]["speech"]
        assert "28.9" not in second.response.speech["plain"]["speech"]


async def test_home_state_uses_local_live_context_without_model(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    class FakeLiveContextApi:
        custom_serializer = None

        def __init__(self) -> None:
            self.tools = [SimpleNamespace(name=LIVE_CONTEXT_TOOL_NAME)]

        async def async_call_tool(self, tool_input: llm.ToolInput):
            assert tool_input.tool_name == LIVE_CONTEXT_TOOL_NAME
            assert tool_input.tool_args == {"domain": "sensor", "area": "卧室"}
            return llm.ToolResult(data=LIVE_CONTEXT_RESULT)

    async def provide_live_context_api(
        self,
        *_args: object,
        **_kwargs: object,
    ) -> None:
        self.llm_api = FakeLiveContextApi()
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_live_context_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass, "卧室温度是多少？", None, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "卧室现在 25.5 度。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_live_context"
    assert trace["route"]["model"] == "live_context_renderer"
    assert trace["route_decision"]["route"] == "local_live_context"
    assert trace["route_decision"]["next_action"] == "call_tool_then_local_render"
    assert trace["route_decision"]["requires_llm"] is False
    assert trace["tools"][0]["phase"] == "call"
    assert trace["tools"][0]["name"] == LIVE_CONTEXT_TOOL_NAME
    assert trace["tools"][0]["args"] == {"domain": "sensor", "area": "卧室"}
    render_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_state_render"
    )
    assert render_span["attrs"]["llm_final_used"] is False
    assert render_span["attrs"]["source"] == "GetLiveContext"


async def test_device_state_uses_targeted_harness_loop_without_model(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    class FakeLiveContextApi:
        custom_serializer = None
        tools: ClassVar = [SimpleNamespace(name=LIVE_CONTEXT_TOOL_NAME)]

        async def async_call_tool(self, tool_input: llm.ToolInput):
            assert tool_input.tool_args == {"domain": "fan"}
            return llm.ToolResult(
                data={
                    "success": True,
                    "result": (
                        "Live Context:\n"
                        "- names: 米家循环扇 风扇\n"
                        "  domain: fan\n"
                        "  state: on\n"
                        "  areas: 客厅\n"
                    ),
                }
            )

    async def provide_live_context_api(self, *_args: object, **_kwargs: object) -> None:
        self.llm_api = FakeLiveContextApi()
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_live_context_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass,
            "风扇现在是开着的还是关着的？",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "米家循环扇 风扇现在开着。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route_decision"]["task_type"] == "device_state_query"
    assert trace["tools"][0]["args"] == {"domain": "fan"}
    outcome = next(
        span for span in trace["timeline_spans"] if span["stage"] == "outcome_evaluated"
    )
    assert outcome["attrs"]["answerable"] is True
    assert outcome["attrs"]["target_covered"] is True
    assert trace["route"]["harness_loop"]["stop_reason"] == "answered"


async def test_device_state_loop_expands_scope_after_unrelated_observation(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )
    tool_args: list[dict[str, str]] = []

    class FakeLiveContextApi:
        custom_serializer = None
        tools: ClassVar = [SimpleNamespace(name=LIVE_CONTEXT_TOOL_NAME)]

        async def async_call_tool(self, tool_input: llm.ToolInput):
            tool_args.append(tool_input.tool_args)
            if len(tool_args) == 1:
                return llm.ToolResult(
                    data={
                        "success": True,
                        "result": (
                            "Live Context:\n- names: 温度\n"
                            "  domain: sensor\n  state: 26\n"
                        ),
                    }
                )
            return llm.ToolResult(
                data={
                    "success": True,
                    "result": (
                        "Live Context:\n- names: 米家循环扇 风扇\n"
                        "  domain: fan\n  state: off\n  areas: 卧室\n"
                    ),
                }
            )

    async def provide_live_context_api(self, *_args: object, **_kwargs: object) -> None:
        self.llm_api = FakeLiveContextApi()
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_live_context_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation."
            "async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass,
            "卧室风扇现在是开着的还是关着的？",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "米家循环扇 风扇现在关着。"
    assert tool_args == [
        {"domain": "fan", "area": "卧室"},
        {"domain": "fan"},
    ]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    loop = trace["route"]["harness_loop"]
    assert loop["step_count"] == 2
    assert loop["final_phase"] == "relax_area"
    assert loop["continuation_reasons"] == ["relax_area_filter"]
    assert loop["outcome_verdict"]["target_covered"] is True


@pytest.mark.parametrize(
    "tool_name", ["GetLiveContext", "homeassistant__GetLiveContext"]
)
async def test_climate_temperature_read_uses_local_live_context_without_model(
    hass, aioclient_mock, mock_config_entry, tool_name
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    class FakeLiveContextApi:
        custom_serializer = None

        def __init__(self) -> None:
            self.tools = [SimpleNamespace(name=tool_name)]

        async def async_call_tool(self, tool_input: llm.ToolInput):
            assert tool_input.tool_name == tool_name
            assert tool_input.tool_args == {"domain": "climate"}
            return llm.ToolResult(
                data={
                    "success": True,
                    "result": (
                        "Live Context:\n"
                        "- names: 卧室空调\n"
                        "  domain: climate\n"
                        "  state: cool\n"
                        "  areas: 卧室\n"
                        "  attributes:\n"
                        "    current_temperature: 27.8\n"
                        "    temperature: 25.5\n"
                    ),
                }
            )

    async def provide_live_context_api(
        self,
        *_args: object,
        **_kwargs: object,
    ) -> None:
        self.llm_api = FakeLiveContextApi()
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_live_context_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass, "现在空调的温度是几度？", None, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert speech == "卧室空调当前 27.8 度，设定 25.5 度。"
    assert speech != "暂时没有本地状态数据。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_live_context"
    assert trace["tools"][0]["args"] == {"domain": "climate"}
    render_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_state_render"
    )
    assert render_span["attrs"]["metrics"] == ["temperature"]
    assert render_span["attrs"]["entities"][0]["attributes"] == {
        "current_temperature": "27.8",
        "temperature": "25.5",
    }


async def test_multi_intent_inventory_and_temperature_answers_both_subtasks(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )
    live_calls: list[dict] = []

    class FakeLiveContextApi:
        custom_serializer = None

        def __init__(self) -> None:
            self.tools = [SimpleNamespace(name=LIVE_CONTEXT_TOOL_NAME)]

        async def async_call_tool(self, tool_input: llm.ToolInput):
            assert tool_input.tool_name == LIVE_CONTEXT_TOOL_NAME
            live_calls.append(dict(tool_input.tool_args))
            return llm.ToolResult(data=LIVE_CONTEXT_RESULT)

    async def provide_live_context_api(
        self,
        *_args: object,
        **_kwargs: object,
    ) -> None:
        self.llm_api = FakeLiveContextApi()
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_live_context_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass,
            "你现在我们家里有哪些设备？家里的温度是什么样的？",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert "我能看到这些设备" in speech
    assert "25.5 度" in speech
    assert live_calls == [{"domain": "sensor"}]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_multi_intent"
    assert trace["route_decision"]["metadata"]["multi_intent"] is True
    assert trace["route_decision"]["metadata"]["final_must_cover"] == [
        "device_inventory_query:0",
        "home_temperature_summary:1",
    ]
    composer = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "spoken_answer_composer"
    )
    assert composer["attrs"]["final_must_cover"] == [
        "device_inventory_query:0",
        "home_temperature_summary:1",
    ]
    stages = [span["stage"] for span in trace["timeline_spans"]]
    assert "multi_intent_plan" in stages
    assert "local_inventory_render" in stages
    assert "local_state_render" in stages


async def test_multi_intent_temperature_and_humidity_answers_both_metrics(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    class FakeLiveContextApi:
        custom_serializer = None

        def __init__(self) -> None:
            self.tools = [SimpleNamespace(name=LIVE_CONTEXT_TOOL_NAME)]

        async def async_call_tool(self, tool_input: llm.ToolInput):
            assert tool_input.tool_name == LIVE_CONTEXT_TOOL_NAME
            return llm.ToolResult(data=LIVE_CONTEXT_RESULT)

    async def provide_live_context_api(
        self,
        *_args: object,
        **_kwargs: object,
    ) -> None:
        self.llm_api = FakeLiveContextApi()
        self.content.append(conversation.SystemContent(content=STATIC_CONTEXT))

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            provide_live_context_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass,
            "卧室温度和湿度分别是多少？",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    speech = result.response.speech["plain"]["speech"]
    assert "卧室现在 25.5 度" in speech
    assert "卧室湿度现在 80.2%" in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_multi_intent"
    assert trace["route_decision"]["metadata"]["final_must_cover"] == [
        "indoor_environment_query:0",
        "indoor_environment_query:1",
    ]


async def test_mixed_multi_intent_keeps_device_state_unchanged(
    hass, aioclient_mock, mock_config_entry
):
    calls: list[dict] = []

    async def turn_off(call):
        calls.append(dict(call.data))

    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set("light.living_room", "on", {"friendly_name": "客厅灯"})
    hass.services.async_register("light", "turn_off", turn_off)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass,
            "关闭客厅灯，然后告诉我卧室温度。",
            None,
            Context(),
            agent_id=agent_id,
        )

    completion.assert_not_called()
    assert calls == []
    assert "逐项准确处理" in result.response.speech["plain"]["speech"]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_multi_intent_clarify"
    assert trace["route"]["terminal_outcome"] == "clarify"
    assert trace["route"]["outcome_verdict"]["answerable"] is False
    assert trace["route_decision"]["metadata"]["completed_subtasks"] == 0
    clarification = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "multi_intent_split_required"
    )
    assert clarification["attrs"]["reason"] == "requires_separate_turns"


async def test_compound_runtime_control_requests_separate_turns_before_dispatch(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_DIAGNOSTIC_TRACES: True},
    )

    with (
        patch(
            "custom_components.llm_gateway.conversation.async_handle_voice_runtime_command",
        ) as runtime_control,
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        ) as completion,
    ):
        result = await conversation.async_converse(
            hass,
            "暂停语音并打开客厅灯。",
            None,
            Context(),
            agent_id=agent_id,
        )

    runtime_control.assert_not_called()
    completion.assert_not_called()
    assert "逐项准确处理" in result.response.speech["plain"]["speech"]


async def test_weather_query_reports_missing_evidence_without_model(
    hass, aioclient_mock, mock_config_entry
):
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )
    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback"
    ) as completion:
        result = await conversation.async_converse(
            hass, "今天天气。", None, Context(), agent_id=agent_id
        )
    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "暂时没有本地天气数据。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["terminal_outcome"] == "failed"
    assert trace["route"]["outcome_verdict"]["answerable"] is False
    assert trace["route"]["harness_loop"]["step_count"] == 1


async def test_weather_query_prefers_ha_weather_entity_over_live_sensor_context(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    _set_weather_jingan(hass)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    result = await conversation.async_converse(
        hass, "室外的天气目前怎么样？", None, Context(), agent_id=agent_id
    )

    speech = result.response.speech["plain"]["speech"]
    assert "静安现在多云" in speech
    assert "26.7 度" in speech
    assert "未来2小时不会下雨" in speech
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_weather"
    assert trace["weather_context_path"]["path"] == "weather_entity"
    assert trace["weather_context_path"]["get_live_context_calls"] == 0
    assert any(span["stage"] == "weather_entity" for span in trace["timeline_spans"])


async def test_weather_single_metric_query_avoids_full_weather_overanswer(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    _set_weather_jingan(hass)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_DIAGNOSTIC_TRACES: True},
    )

    result = await conversation.async_converse(
        hass, "外面的风速是多少？", None, Context(), agent_id=agent_id
    )

    speech = result.response.speech["plain"]["speech"]
    assert speech == "静安现在西风，风速 1 km/h。"
    assert "湿度" not in speech
    assert "能见度" not in speech
    assert "未来2小时" not in speech


async def test_explicit_all_lights_executes_batch_without_clarification(
    hass, aioclient_mock, mock_config_entry
):
    calls: list[dict] = []

    async def turn_on(call):
        calls.append(dict(call.data))

    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set("light.desk", "off", {"friendly_name": "书桌灯"})
    hass.states.async_set("light.monitor", "off", {"friendly_name": "显示器挂灯"})
    hass.services.async_register("light", "turn_on", turn_on)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_DIAGNOSTIC_TRACES: True},
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass, "打开所有灯。", None, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "已向所有灯发送打开请求。"
    assert calls == [
        {ATTR_ENTITY_ID: ["light.desk"]},
        {ATTR_ENTITY_ID: ["light.monitor"]},
    ]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    execute_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_capability_execute"
    )
    assert execute_span["attrs"]["action_trace"]["target_scope"] == "all"


async def test_explicit_all_lights_reports_partial_batch_failure(
    hass, aioclient_mock, mock_config_entry
):
    calls: list[dict] = []

    async def turn_on(call):
        calls.append(dict(call.data))
        if call.data[ATTR_ENTITY_ID] == ["light.monitor"]:
            raise RuntimeError("device timed out")

    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    hass.states.async_set("light.desk", "off", {"friendly_name": "书桌灯"})
    hass.states.async_set("light.monitor", "off", {"friendly_name": "显示器挂灯"})
    hass.services.async_register("light", "turn_on", turn_on)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_DIAGNOSTIC_TRACES: True},
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
    ) as completion:
        result = await conversation.async_converse(
            hass, "打开所有灯。", None, Context(), agent_id=agent_id
        )

    completion.assert_not_called()
    assert (
        result.response.speech["plain"]["speech"]
        == "已向 1 个灯发送打开请求，1 个发送失败。"
    )
    assert calls == [
        {ATTR_ENTITY_ID: ["light.desk"]},
        {ATTR_ENTITY_ID: ["light.monitor"]},
    ]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    execute_span = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "local_capability_execute"
    )
    assert execute_span["status"] == "warning"
    [failed] = execute_span["attrs"]["action_trace"]["failed_entities"]
    assert failed["entity_id"] == "light.monitor"
    assert failed["reason"] == "RuntimeError"
    assert failed["dispatch_status"] == "failed"
    assert failed["context_id"]


async def test_weather_forecast_uses_ha_weather_forecast_service_before_search(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    _set_weather_jingan(hass)
    calls: list[dict[str, object]] = []
    today = dt_util.now().date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    async def get_forecasts(call):
        calls.append(dict(call.data))
        return {
            "weather.jingan": {
                "forecast": [
                    {
                        "condition": "rainy",
                        "datetime": f"{yesterday.isoformat()}T00:00:00+08:00",
                        "temperature": 30.0,
                        "templow": 24.0,
                        "precipitation": 1.0,
                        "humidity": 72,
                        "wind_bearing": "西风",
                    },
                    {
                        "condition": "rainy",
                        "datetime": f"{tomorrow.isoformat()}T00:00:00+08:00",
                        "temperature": 27.0,
                        "templow": 22.0,
                        "precipitation": 2.0,
                        "humidity": 78,
                        "wind_bearing": "东风",
                    },
                ]
            }
        }

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_SEARCH_ENABLED: True,
            CONF_TAVILY_API_KEY: "tvly-test",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    result = await conversation.async_converse(
        hass, "静安明天的天气怎么样？", None, Context(), agent_id=agent_id
    )

    speech = result.response.speech["plain"]["speech"]
    assert "静安明天天气" in speech
    assert "有雨" in speech
    assert "22 到 27 度" in speech
    assert calls == [{"entity_id": "weather.jingan", "type": "daily"}]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["route"]["kind"] == "local_weather"
    assert trace["search_debug"]["searched"] is False
    assert trace["weather_context_path"]["path"] == "weather_entity"


@pytest.mark.parametrize("unexpected_live_context", [False, True])
async def test_explicit_web_weather_search_keeps_committed_tool_scope(
    hass, aioclient_mock, mock_config_entry, unexpected_live_context
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(
        "https://api.tavily.com/search",
        json={
            "results": [
                {
                    "title": "上海天气",
                    "url": "https://weather.example/shanghai",
                    "content": "今天多云。",
                }
            ]
        },
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_SEARCH_ENABLED: True,
            CONF_TAVILY_API_KEY: "tvly-test",
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )
    responses = iter(
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "search-1",
                        "type": "function",
                        "function": {
                            "name": "search_web",
                            "arguments": '{"query":"上海 今天 天气","max_results":2}',
                        },
                    }
                ],
            },
            (
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "live-1",
                            "type": "function",
                            "function": {
                                "name": LIVE_CONTEXT_TOOL_NAME,
                                "arguments": "{}",
                            },
                        }
                    ],
                }
                if unexpected_live_context
                else {"role": "assistant", "content": "今天多云。"}
            ),
        ]
    )

    async def fake_completion(**kwargs: object):
        return SimpleNamespace(
            message=next(responses),
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ):
        result = await conversation.async_converse(
            hass, "帮我网上查一下今天的天气。", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == (
        "这个请求不允许执行该工具。" if unexpected_live_context else "今天多云。"
    )
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["search_debug"]["searched"]
    assert trace["search_gate"]["decision"] == "external_search_requested"
    assert trace["weather_context_path"]["search_fallback"] is True
    assert any(span["stage"] == "search_started" for span in trace["timeline_spans"])
    assert "search" in [event["earcon_name"] for event in trace["earcons"]]
    assert any(
        event["state"] == "searching" for event in trace["display_status"]["events"]
    )
    assert (
        len(
            [
                tool
                for tool in trace["tools"]
                if tool["phase"] == "call" and tool["name"] == LIVE_CONTEXT_TOOL_NAME
            ]
        )
        == 0
    )


@pytest.mark.parametrize("action_first", [False, True])
async def test_out_of_scope_tool_blocks_entire_mixed_batch_before_dispatch(
    hass, aioclient_mock, mock_config_entry, action_first
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_LLM_HASS_API: "assist",
            CONF_SEARCH_ENABLED: True,
            CONF_TAVILY_API_KEY: "tvly-test",
            CONF_DIAGNOSTIC_TRACES: True,
        },
    )
    calls = [
        {
            "id": "allowed-search",
            "type": "function",
            "function": {
                "name": "search_web",
                "arguments": '{"query":"上海静安 麦当劳"}',
            },
        },
        {
            "id": "unadvertised-action",
            "type": "function",
            "function": {
                "name": "intent__HassTurnOn",
                "arguments": '{"domain":"light","name":"卧室灯"}',
            },
        },
    ]
    if action_first:
        calls.reverse()
    with (
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
            return_value=SimpleNamespace(
                message={"role": "assistant", "tool_calls": calls},
                provider={"name": "primary", "fallback_used": False},
                attempts=[],
            ),
        ),
        patch.object(llm.APIInstance, "async_call_tool") as ha_call,
        patch(
            "custom_components.llm_gateway.tools_registry.async_execute_search_tool"
        ) as search_call,
    ):
        result = await conversation.async_converse(
            hass,
            "上海静安附近最近的麦当劳在哪里？",
            None,
            Context(),
            agent_id=agent_id,
        )
    ha_call.assert_not_called()
    search_call.assert_not_called()
    assert result.response.speech["plain"]["speech"] == "这个请求不允许执行该工具。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    blocked = [
        span for span in trace["timeline_spans"] if span["stage"] == "tool_policy_block"
    ]
    assert len(blocked) == 1
    assert not any(span["stage"] == "tool_result" for span in trace["timeline_spans"])


async def test_converse_records_high_risk_confirmation_feedback(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(
        CHAT_URL,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "HassTurnOn",
                                    "arguments": '{"domain":"lock","name":"前门门锁"}',
                                },
                            }
                        ],
                    }
                }
            ]
        },
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    result = await conversation.async_converse(
        hass, "打开前门", None, Context(), agent_id=agent_id
    )

    assert "确认" in result.response.speech["plain"]["speech"]
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert "confirmation" in [event["earcon_name"] for event in trace["earcons"]]
    assert trace["debug_flags"]["high_risk"] is True
    assert trace["display_status"]["latest"]["state"] == "confirming"
    assert trace["display_status"]["latest"]["action_buttons"] == [
        "confirm",
        "cancel",
        "open_panel",
    ]


async def test_home_state_missing_tool_reports_failed_query(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    async def fake_completion(**kwargs: object):
        return SimpleNamespace(
            message={"role": "assistant", "content": ""},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ):
        result = await conversation.async_converse(
            hass, "卧室温度是多少？", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == "暂时没有本地状态数据。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["first_response_decision"]["task_type"] == "indoor_environment_query"
    assert trace["final_speech_text"] == "暂时没有本地状态数据。"
    assert trace["route"]["terminal_outcome"] == "failed"
    assert trace["route"]["outcome_verdict"]["answerable"] is False


async def test_high_risk_empty_final_gets_confirmation_fallback(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    async def fake_completion(**kwargs: object):
        return SimpleNamespace(
            message={"role": "assistant", "content": ""},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ):
        result = await conversation.async_converse(
            hass, "打开前门门锁", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == "这个需要确认。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["first_response_decision"]["task_type"] == "high_risk"
    assert trace["debug_flags"]["high_risk"] is True
    assert trace["final_speech_text"] == "这个需要确认。"


async def test_converse_records_plain_feedback_without_search_overplay(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    result = await conversation.async_converse(
        hass, "卧室现在多少度", None, Context(), agent_id=agent_id
    )

    # No live-context evidence is available, so the honest local answer is
    # spoken once and the model is never asked to fabricate a reading.
    assert result.response.speech["plain"]["speech"] == "暂时没有本地状态数据。"
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    names = [event["earcon_name"] for event in trace["earcons"]]
    assert names == ["captured", "failure"]
    assert "search" not in names
    assert "thinking" not in names
    assert trace["route"]["terminal_outcome"] == "failed"
    assert trace["route"]["outcome_verdict"]["answerable"] is False
    assert trace["display_status"]["latest"]["state"] == "done"


async def test_converse_records_failure_feedback_trace(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.api.LLMGatewayClient.async_chat_completion",
        side_effect=LLMGatewayConnectionError("timeout"),
    ):
        result = await conversation.async_converse(
            hass, "请写一段关于空调保养的短文", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == GATEWAY_ERROR_SPEECH
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["status"] == "error"
    assert "failure" in [event["earcon_name"] for event in trace["earcons"]]
    assert trace["display_status"]["latest"]["state"] == "failed"


async def test_converse_voice_pause_command_calls_local_service(
    hass, aioclient_mock, mock_config_entry
):
    calls = []

    async def handle_pause(call):
        calls.append(dict(call.data))

    hass.services.async_register("rest_command", "kukui_voice_pause", handle_pause)
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    result = await conversation.async_converse(
        hass, "闭嘴 5 分钟", None, Context(), agent_id=agent_id
    )

    assert result.response.speech["plain"]["speech"] == "我会停止响应语音唤醒 5 分钟。"
    assert calls == [{"seconds": 300, "reason": "voice_command"}]


async def test_converse_voice_resume_command_calls_local_service(
    hass, aioclient_mock, mock_config_entry
):
    calls = []

    async def handle_resume(call):
        calls.append(dict(call.data))

    hass.services.async_register("rest_command", "kukui_voice_resume", handle_resume)
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    result = await conversation.async_converse(
        hass, "恢复语音唤醒", None, Context(), agent_id=agent_id
    )

    assert result.response.speech["plain"]["speech"] == "语音唤醒已恢复。"
    assert calls == [{}]


async def test_converse_sanitizes_markdown_for_tts(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(
        CHAT_URL,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "这是 **重要** 内容。第二句。需要详细说明吗？",
                    }
                }
            ]
        },
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    result = await conversation.async_converse(
        hass, "说明一下", None, Context(), agent_id=agent_id
    )
    assert result.response.speech["plain"]["speech"] == "这是 重要 内容。第二句。"
    assert result.continue_conversation is False


@pytest.mark.parametrize(
    ("repaired", "continues"),
    [
        (
            (
                "李清照很有代表性的名作是《如梦令·常记溪亭日暮》。"
                "全文是：常记溪亭日暮，沉醉不知归路。"
            ),
            False,
        ),
        ("李清照的《如梦令》很有名。想听全文吗？", True),
    ],
)
async def test_converse_retries_unsafe_reasoning_repetition_output(
    hass, aioclient_mock, mock_config_entry, repaired, continues
):
    unsafe = (
        "We need to respond with spoken answer, plain text, no markdown. "
        "The user wants to search and give the full text. "
        'Likely "如梦令·常记溪亭日暮". ' + 'She also wrote "如梦令·常记溪亭日暮". ' * 12
    )
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    completions = iter(
        [
            {"role": "assistant", "content": unsafe},
            {
                "role": "assistant",
                "content": repaired,
            },
        ]
    )
    completion_calls = []

    async def fake_completion(**kwargs: object):
        completion_calls.append(kwargs)
        return SimpleNamespace(
            message=next(completions),
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
        },
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ):
        result = await conversation.async_converse(
            hass,
            "搜索，并且给出李清照最有名的词作的全文。",
            None,
            Context(),
            agent_id=agent_id,
        )

    assert result.response.speech["plain"]["speech"] == repaired
    assert result.continue_conversation is continues
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["status"] == "complete"
    assert trace["route"]["terminal_outcome"] != "failed"
    assert trace["display_status"]["latest"]["state"] == "done"
    spans = trace["timeline_spans"]
    validator = next(
        span for span in spans if span["stage"] == "output_contract_validator"
    )
    retry = next(span for span in spans if span["stage"] == "output_contract_retry")
    assert validator["attrs"]["reason"] == "reasoning_repetition_leak"
    assert validator["attrs"]["reason_label"] == "内部推理文本泄漏并出现重复循环"
    assert retry["attrs"]["result"] == "repaired"
    assert trace["raw_payload"]["speech"]["raw"].startswith("We need to respond")
    assert trace["raw_payload"]["speech"]["final"].startswith("李清照")
    assert len(completion_calls) == 2
    repair_call = completion_calls[-1]
    assert repair_call["tools"] is None
    assert repair_call["tool_choice"] == "none"
    assert "被拦截的输出片段" in repair_call["messages"][-1]["content"]


@pytest.mark.parametrize("repair_result", ["rejected", "empty", "provider_error"])
async def test_failed_output_repair_records_terminal_failure(
    hass, aioclient_mock, mock_config_entry, repair_result
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_DIAGNOSTIC_TRACES: True, CONF_TRACE_INCLUDE_RAW_MESSAGES: True},
    )
    unsafe = "We need to respond with spoken answer, plain text, no markdown."
    completion_calls = 0

    async def fake_completion(**kwargs: object):
        nonlocal completion_calls
        completion_calls += 1
        if completion_calls == 2 and repair_result == "provider_error":
            raise LLMGatewayConnectionError("Repair provider unavailable")
        content = unsafe if completion_calls == 1 or repair_result == "rejected" else ""
        return SimpleNamespace(
            message={"role": "assistant", "content": content},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=fake_completion,
    ):
        result = await conversation.async_converse(
            hass, "我不知道，请直接告诉我谜底。", None, Context(), agent_id=agent_id
        )

    assert "自动重试失败" in result.response.speech["plain"]["speech"]
    assert result.continue_conversation is False
    assert completion_calls == 2
    trace = mock_config_entry.runtime_data.trace_store.snapshot()["records"][0]
    assert trace["status"] == "error"
    assert trace["route"]["terminal_outcome"] == "failed"
    assert trace["route"]["outcome_verdict"] == {
        "answerable": False,
        "reason": "output_contract_failed",
    }
    assert trace["display_status"]["latest"]["state"] == "failed"
    retry = next(
        span
        for span in trace["timeline_spans"]
        if span["stage"] == "output_contract_retry"
    )
    assert retry["attrs"]["result"] == (
        "repair_failed_contract"
        if repair_result == "rejected"
        else "repair_unavailable"
    )


async def test_converse_deep_route_submits_background_task(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    with patch(
        "custom_components.llm_gateway.runtime.DeepTaskManager.submit",
        return_value="task-1",
    ) as submit:
        result = await conversation.async_converse(
            hass, "请深度分析整个控制管线", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == DEEP_TASK_ACK_SPEECH
    submit.assert_called_once()


async def test_converse_blocks_high_risk_tool_without_confirmation(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(
        CHAT_URL,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "HassTurnOn",
                                    "arguments": '{"domain":"lock","name":"前门门锁"}',
                                },
                            }
                        ],
                    }
                }
            ]
        },
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    result = await conversation.async_converse(
        hass, "打开前门", None, Context(), agent_id=agent_id
    )
    assert "确认" in result.response.speech["plain"]["speech"]


async def test_converse_gateway_timeout_returns_spoken_error(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    with patch(
        "custom_components.llm_gateway.api.LLMGatewayClient.async_chat_completion",
        side_effect=LLMGatewayConnectionError("timeout"),
    ):
        result = await conversation.async_converse(
            hass, "请写一段关于空调保养的短文", None, Context(), agent_id=agent_id
        )

    assert result.response.speech["plain"]["speech"] == GATEWAY_ERROR_SPEECH


async def test_converse_falls_back_to_secondary_provider_and_traces_attempts(
    hass, aioclient_mock, mock_config_entry
):
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        options={
            **mock_config_entry.options,
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
            CONF_PROVIDER_PROFILES: (
                '{"providers":[{"name":"fallback","base_url":"'
                + FALLBACK_BASE_URL
                + '","api_key":"fallback-key","models":{"fast":"fallback-fast"}}]}'
            ),
        },
    )
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    aioclient_mock.post(CHAT_URL, status=500, text="primary down")
    aioclient_mock.post(
        FALLBACK_CHAT_URL,
        json={
            "choices": [
                {"message": {"role": "assistant", "content": "已切到备用 provider。"}}
            ]
        },
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, mock_config_entry.entry_id)
    agent_id = entities[0].entity_id

    result = await conversation.async_converse(
        hass, "你好", None, Context(), agent_id=agent_id
    )

    assert result.response.speech["plain"]["speech"] == "已切到备用 provider。"
    traces = mock_config_entry.runtime_data.trace_store.snapshot()["records"]
    attempts = traces[0]["route"]["provider_attempts"]
    assert traces[0]["route"]["provider"]["name"] == "fallback"
    assert [attempt["provider"] for attempt in attempts] == ["primary", "fallback"]
    assert attempts[0]["retryable"] is True
    assert traces[0]["raw_payload"]["speech"] == {
        "raw": "已切到备用 provider。",
        "grounded": "已切到备用 provider。",
        "final": "已切到备用 provider。",
        "tts_cleaned": True,
    }


def test_format_tool_strips_unsupported_sentinels_and_top_level_keys(
    monkeypatch,
) -> None:
    class _Unsupported:
        """Fake probatio _Unsupported sentinel."""

    unsupported = _Unsupported()

    class _FakeTool(llm.Tool):
        name = "test_tool"
        description = "Test HA 2026.11 schema sanitization"
        parameters = vol.Schema({vol.Required("name"): str})

        async def async_call(self, hass, tool_input, llm_context):
            return {}

    fake_probatio = SimpleNamespace(
        UNSUPPORTED=unsupported,
        to_openapi=lambda *_args, **_kwargs: {
            "type": "object",
            "anyOf": [{"type": "string"}],
            "properties": {
                "name": {"type": "string"},
                "ignored": unsupported,
                "nested": {
                    "type": "array",
                    "items": [unsupported, {"type": "string"}],
                },
            },
            "required": ["name"],
        },
    )
    monkeypatch.setattr(conv_mod, "probatio", fake_probatio)

    formatted = conv_mod._format_tool(_FakeTool(), None)
    params = formatted["function"]["parameters"]

    assert "anyOf" not in params
    assert "ignored" not in params["properties"]
    assert params["properties"]["nested"]["items"] == [{"type": "string"}]
    # Must serialize cleanly without TypeError in api._request
    assert json.dumps(formatted, ensure_ascii=False)


def test_normalize_tool_args_widens_live_context_for_multi_target_queries() -> None:
    widened = conv_mod._normalize_tool_args(
        "GetLiveContext",
        {"domain": "switch", "area": "卧室", "name": "卧室自动温控"},
        user_text="卧室自动温控和空调静音都开着吗？",
    )
    assert "name" not in widened
    assert "area" not in widened
    assert "domain" not in widened

    single = conv_mod._normalize_tool_args(
        "GetLiveContext",
        {"domain": "switch", "area": "卧室", "name": "卧室自动温控"},
        user_text="卧室自动温控开着吗？",
    )
    assert single == {"domain": "switch", "area": "卧室", "name": "卧室自动温控"}
