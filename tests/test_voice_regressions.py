"""Regression tests for voice turn failures (todo, mutation guard, weather, clarify, state, UI)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.components import conversation
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import Context, SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.llm_gateway.providers import ChatFallbackResult
from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.const import (
    CONF_DIAGNOSTIC_TRACES,
    CONF_TRACE_INCLUDE_RAW_MESSAGES,
    DEFAULT_BASE_URL,
)
from custom_components.llm_gateway.dialogue import (
    DialogueFrameStack,
    dialogue_frame_from_route,
    resolve_dialogue_transaction,
)
from custom_components.llm_gateway.static_context import render_scalar_state_answer

MODELS_URL = f"{DEFAULT_BASE_URL}/models"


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
            "condition_desc": "多云",
            "supported_features": 3,
        },
    )


def _register_jingan_forecasts(hass) -> list[dict]:
    calls: list[dict] = []
    today = dt_util.now().date()
    tomorrow = today + timedelta(days=1)

    async def get_forecasts(call):
        calls.append(dict(call.data))
        return {
            "weather.jingan": {
                "forecast": [
                    {
                        "condition": "rainy",
                        "datetime": f"{today.isoformat()}T00:00:00+08:00",
                        "temperature": 25.0,
                        "templow": 19.0,
                        "precipitation": 1.5,
                        "humidity": 80,
                        "wind_bearing": "东风",
                    },
                    {
                        "condition": "sunny",
                        "datetime": f"{tomorrow.isoformat()}T00:00:00+08:00",
                        "temperature": 22.0,
                        "templow": 14.0,
                        "precipitation": 0.0,
                        "humidity": 55,
                        "wind_bearing": "东北风",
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
    return calls


def test_todo_add_edit_variant_routes_deterministically() -> None:
    """'编辑...列表，添加一个...这个代办事项' parses as todo_add without typo leaks."""
    decision = decide_route("请你编辑这个待办事项列表，添加一个检查最近的日志这个代办事项。")
    assert decision.route == "local_action"
    assert decision.task_family == "list_management"
    assert decision.matched_capability == "todo_add"


async def test_unverified_mutation_claim_guard_retries_and_blocks_fake_claim(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """Claiming a mutation with 0 tool calls triggers tool_choice='required' and blocks fake claim."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    hass.states.async_set("todo.dai_ban_shi_xiang", "0", {"friendly_name": "待办事项"})
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist", CONF_DIAGNOSTIC_TRACES: True},
    )

    import voluptuous as vol

    class _FakeToolsApi:
        custom_serializer = None
        tools = [SimpleNamespace(name="HassTurnOn", description="Turn on", parameters=vol.Schema({}))]

    async def _provide_api(self, *_args, **_kwargs):
        self.llm_api = _FakeToolsApi()

    calls_seen: list[str | None] = []

    async def _fake_completion(**kwargs):
        calls_seen.append(kwargs.get("tool_choice"))
        return ChatFallbackResult(
            message={"role": "assistant", "content": "已为你修改待办事项并完成标记。"},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with (
        patch(
            "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
            _provide_api,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
            side_effect=_fake_completion,
        ),
    ):
        result = await conversation.async_converse(
            hass,
            "帮我按优先级修改一下待办事项的顺序。",
            None,
            Context(),
            agent_id=agent_id,
        )

    assert "required" in calls_seen
    speech = result.response.speech["plain"]["speech"]
    assert "未能实际执行" in speech
    assert "已为你修改" not in speech


async def test_weather_advice_prose_not_blocked_by_mutation_guard(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """Normal English weather advice containing 'set to drop' must not trigger mutation guard."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    _set_weather_jingan(hass)
    _register_jingan_forecasts(hass)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist", CONF_DIAGNOSTIC_TRACES: True},
    )

    seen_messages: list[list[dict]] = []

    async def _fake_completion(**kwargs):
        seen_messages.append(kwargs["messages"])
        return ChatFallbackResult(
            message={
                "role": "assistant",
                "content": "Tomorrow will be sunny around 14 to 22 degrees, and temperatures are set to drop in the evening so bring a light jacket.",
            },
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=_fake_completion,
    ):
        result = await conversation.async_converse(
            hass,
            "What's tomorrow's weather and what should I wear?",
            None,
            Context(),
            agent_id=agent_id,
        )

    speech = result.response.speech["plain"]["speech"]
    assert "jacket" in speech
    assert len(seen_messages) == 1
    assert any(
        "Local weather forecast context" in str(m.get("content") or "")
        for m in seen_messages[0]
        if m.get("role") == "system"
    )


async def test_english_tomorrow_weather_answers_locally_in_english(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """'What's tomorrow's weather?' resolves home weather.jingan forecast and replies in English."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    _set_weather_jingan(hass)
    calls = _register_jingan_forecasts(hass)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist", CONF_DIAGNOSTIC_TRACES: True},
    )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback"
    ) as llm_call:
        result = await conversation.async_converse(
            hass, "What's tomorrow's weather?", None, Context(), agent_id=agent_id
        )

    llm_call.assert_not_called()
    assert calls == [{"entity_id": "weather.jingan", "type": "daily"}]
    speech = result.response.speech["plain"]["speech"]
    assert "Jing'an" in speech
    assert "tomorrow" in speech.lower()
    assert "sunny" in speech.lower()


def test_dialogue_resolves_short_and_embedded_location() -> None:
    """Pending location slot accepts both 'Shanghai.' and embedded 'in Shanghai.' replies."""
    for reply in ("Shanghai.", "You should be fully aware that I'm currently in Shanghai."):
        stack = DialogueFrameStack()
        frame = dialogue_frame_from_route("frame-weather", decide_route("What's tomorrow's weather?"))
        assert frame is not None
        stack.push(frame)
        res = resolve_dialogue_transaction(reply, stack)
        assert res.relation == "slot_fill"
        assert res.slot_updates.get("location_hint") == "Shanghai"


def test_plural_light_state_query_filters_on_lights_and_cleans_names() -> None:
    """Plural bedroom light state query filters active lights and strips SKU/duplicate '灯'."""
    route = decide_route("现在卧室哪些灯是开着的？")
    live_ctx = (
        "Live Context:\n"
        "- names: Yeelight E27 400lm智能灯泡 V2 灯\n"
        "  domain: light\n"
        "  state: on\n"
        "  areas: 卧室\n"
        "- names: 卧室 LED光感台灯 灯\n"
        "  domain: light\n"
        "  state: off\n"
        "  areas: 卧室\n"
    )
    rendered = render_scalar_state_answer(
        "现在卧室哪些灯是开着的？",
        {"success": True, "result": live_ctx},
        task_type=route.task_type,
        route_decision=route,
    )
    assert rendered.answerable is True
    assert "开着的有" in rendered.speech
    assert "灯泡" in rendered.speech
    assert "400lm" not in rendered.speech
    assert "灯泡 灯" not in rendered.speech


async def test_privacy_clear_history_and_ui_go_home(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """'清除所有对话历史。' clears memory & frames; '回到主界面。' routes to ui_go_home."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist", CONF_DIAGNOSTIC_TRACES: True, CONF_TRACE_INCLUDE_RAW_MESSAGES: True},
    )
    runtime = mock_config_entry.runtime_data
    await runtime.memory.async_record_turn("conv-1", "你好", "你好。")
    assert runtime.memory._sessions

    res_clear = await conversation.async_converse(
        hass, "清除所有对话历史。", "conv-1", Context(), agent_id=agent_id
    )
    assert "已清除对话历史" in res_clear.response.speech["plain"]["speech"]
    assert not runtime.memory._sessions

    home_route = decide_route("回到主界面。")
    assert home_route.matched_capability == "ui_go_home"
    res_home = await conversation.async_converse(
        hass, "回到主界面。", None, Context(), agent_id=agent_id
    )
    assert "已返回主界面" in res_home.response.speech["plain"]["speech"]
