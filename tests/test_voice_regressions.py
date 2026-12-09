"""Regression tests for voice turn failures (todo, mutation guard, weather, clarify, state, UI)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, ClassVar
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
        tools: ClassVar[list[Any]] = [
            SimpleNamespace(name="HassTurnOn", description="Turn on", parameters=vol.Schema({}))
        ]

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


async def test_ephemeral_prompts_do_not_leak_across_turns(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """Weather forecast context and FORCED_FINAL_CONTRACT must stay out of chat_log.content."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    _set_weather_jingan(hass)
    _register_jingan_forecasts(hass)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist", CONF_DIAGNOSTIC_TRACES: True},
    )

    seen_calls: list[list[dict]] = []

    async def _fake_completion(**kwargs):
        seen_calls.append(kwargs["messages"])
        if len(seen_calls) == 1:
            return ChatFallbackResult(
                message={"role": "assistant", "content": "Tomorrow is sunny, bring a light jacket."},
                provider={"name": "primary", "fallback_used": False},
                attempts=[],
            )
        return ChatFallbackResult(
            message={"role": "assistant", "content": "Sure, happy to help."},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=_fake_completion,
    ):
        res1 = await conversation.async_converse(
            hass,
            "What's tomorrow's weather and what should I wear?",
            "conv-ephemeral",
            Context(),
            agent_id=agent_id,
        )
        res2 = await conversation.async_converse(
            hass,
            "你好呀",
            res1.conversation_id,
            Context(),
            agent_id=agent_id,
        )

    assert len(seen_calls) == 2
    # Turn 1 received ephemeral local weather forecast context + English reminder.
    assert any(
        "Local weather forecast context" in str(m.get("content") or "")
        for m in seen_calls[0]
        if m.get("role") == "system"
    )
    # Turn 2 MUST NOT inherit Turn 1's weather forecast context or English reminder.
    assert not any(
        "Local weather forecast context" in str(m.get("content") or "")
        for m in seen_calls[1]
        if m.get("role") == "system"
    )
    assert not any(
        "The user is speaking English" in str(m.get("content") or "")
        for m in seen_calls[1]
        if m.get("role") == "system"
    )
    assert res2.response.speech["plain"]["speech"]


async def test_session_memory_replaces_stale_slice_instead_of_accumulating(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """_async_compose_turn_context replaces prior session_memory system messages."""
    from custom_components.llm_gateway.context import TurnContextRequest

    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    agent_id = await _setup_agent(hass, mock_config_entry, {})
    agent = conversation.async_get_agent(hass, agent_id)
    runtime = mock_config_entry.runtime_data

    chat_log = conversation.ChatLog(hass, "conv-mem-replace")
    chat_log.content.append(conversation.SystemContent(content="Base system prompt"))
    chat_log.content.append(conversation.UserContent(content="hello"))

    await runtime.memory.async_record_turn("conv-mem-replace", "turn1", "reply1")
    await agent._async_compose_turn_context(
        chat_log,
        runtime,
        TurnContextRequest(conversation_id="conv-mem-replace", route_kind="fast", task_type="general_conversation"),
        "run-1",
    )
    await runtime.memory.async_record_turn("conv-mem-replace", "turn2", "reply2")
    await agent._async_compose_turn_context(
        chat_log,
        runtime,
        TurnContextRequest(conversation_id="conv-mem-replace", route_kind="fast", task_type="general_conversation"),
        "run-2",
    )

    mem_slices = [
        item.content
        for item in chat_log.content
        if isinstance(item, conversation.SystemContent)
        and "以下是助手可用的本地记忆。" in str(item.content or "")
    ]
    assert len(mem_slices) == 1
    assert "turn2" in mem_slices[0]


async def test_lazy_provide_llm_data_skipped_on_local_fast_paths(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """Local fast-paths (time/calendar, stable fact, local weather) skip async_provide_llm_data."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    _set_weather_jingan(hass)
    _register_jingan_forecasts(hass)
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist", CONF_DIAGNOSTIC_TRACES: True},
    )

    with patch(
        "homeassistant.components.conversation.ChatLog.async_provide_llm_data",
        autospec=True,
    ) as provide_mock:
        res_time = await conversation.async_converse(
            hass, "现在几点了？", None, Context(), agent_id=agent_id
        )
        res_weather = await conversation.async_converse(
            hass, "What's tomorrow's weather?", None, Context(), agent_id=agent_id
        )

    assert res_time.response.speech["plain"]["speech"]
    assert res_weather.response.speech["plain"]["speech"]
    provide_mock.assert_not_called()


def test_entity_inventory_trimmed_when_only_non_ha_tools_exposed() -> None:
    """Entity inventory should be trimmed for search_web, todo_*, and timer_control turns."""
    from custom_components.llm_gateway.conversation import _needs_ha_entity_inventory

    search_route = decide_route("帮我网上查一下今天的天气")
    todo_route = decide_route("帮我整理一下待办事项里的优先级")
    timer_route = decide_route("设一个5分钟的计时器")
    home_route = decide_route("客厅灯开着吗？")

    assert not _needs_ha_entity_inventory(
        [{"type": "function", "function": {"name": "search_web"}}], search_route
    )
    assert not _needs_ha_entity_inventory(
        [{"type": "function", "function": {"name": "todo_get_items"}}], todo_route
    )
    assert not _needs_ha_entity_inventory(
        [{"type": "function", "function": {"name": "timer_control"}}], timer_route
    )
    assert _needs_ha_entity_inventory(
        [{"type": "function", "function": {"name": "GetLiveContext"}}], home_route
    )
    assert _needs_ha_entity_inventory(
        [{"type": "function", "function": {"name": "HassTurnOn"}}],
        decide_route("把卧室灯调暗一点"),
    )


async def test_dialogue_frames_do_not_accumulate_empty_entries_and_prune_ttl(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """Normal turns must not leave empty DialogueFrameStack entries; stale frames are pruned."""
    import time

    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    agent_id = await _setup_agent(hass, mock_config_entry, {})
    agent = conversation.async_get_agent(hass, agent_id)

    await conversation.async_converse(
        hass, "现在几点了？", "conv-no-frame-1", Context(), agent_id=agent_id
    )
    await conversation.async_converse(
        hass, "现在几点了？", "conv-no-frame-2", Context(), agent_id=agent_id
    )
    assert agent._dialogue_frames == {}

    # Seed an expired frame and verify pruning evicts it.
    stack = DialogueFrameStack()
    frame = dialogue_frame_from_route("f-stale", decide_route("明天的天气怎么样？"))
    assert frame is not None
    stack.push(frame)
    agent._dialogue_frames["stale-key"] = stack
    agent._dialogue_frames_updated_at["stale-key"] = time.monotonic() - 3600.0
    agent._prune_dialogue_frames()
    assert "stale-key" not in agent._dialogue_frames


async def test_satellite_area_id_fallback_passed_to_turn_context(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """When route_decision has no explicit area, satellite area_id is passed into TurnContextRequest."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    agent_id = await _setup_agent(hass, mock_config_entry, {})
    area = ar.async_get(hass).async_create("书房")
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={("llm_gateway", "sat-study")},
        name="Study Satellite",
    )
    dev_reg.async_update_device(device.id, area_id=area.id)

    agent = conversation.async_get_agent(hass, agent_id)
    captured_requests = []
    orig_compose = agent._async_compose_turn_context

    async def _capture_compose(chat_log, runtime, request, run_id):
        captured_requests.append(request)
        return await orig_compose(chat_log, runtime, request, run_id)

    async def _fake_completion(**_kwargs):
        return ChatFallbackResult(
            message={"role": "assistant", "content": "好的。"},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with (
        patch.object(agent, "_async_compose_turn_context", side_effect=_capture_compose),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
            side_effect=_fake_completion,
        ),
    ):
        await conversation.async_converse(
            hass,
            "给我讲个简短笑话",
            "conv-sat-area",
            Context(),
            agent_id=agent_id,
            device_id=device.id,
        )

    assert len(captured_requests) == 1
    assert captured_requests[0].area_id == area.id


async def test_weather_context_uses_effective_text_for_metric_and_language(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """_async_try_weather_context uses effective_text (not raw user_input.text)."""
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    _set_weather_jingan(hass)
    _register_jingan_forecasts(hass)
    agent_id = await _setup_agent(hass, mock_config_entry, {})
    agent = conversation.async_get_agent(hass, agent_id)

    user_input = conversation.ConversationInput(
        text="上海",
        context=Context(),
        conversation_id="conv-weather-eff",
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=agent_id,
    )
    chat_log = conversation.ChatLog(hass, "conv-weather-eff")
    chat_log.content.append(conversation.UserContent(content="上海"))
    effective_text = "What is the weather in Shanghai tomorrow?"
    route_decision = decide_route(effective_text)
    from custom_components.llm_gateway.first_response import decide_first_response

    first_response = decide_first_response(effective_text, route_decision)
    runtime = mock_config_entry.runtime_data
    run_id = runtime.voice_runs.start(conversation_id="conv-weather-eff", user_text="上海")
    turn_token = runtime.turn_controller.start(run_id, scope="default").token

    res = await agent._async_try_weather_context(
        user_input,
        chat_log,
        0.0,
        first_response,
        route_decision,
        run_id,
        turn_token,
        effective_text=effective_text,
    )
    assert res is not None
    speech = res.response.speech["plain"]["speech"]
    # English effective_text yields English weather answer even though raw user_input.text was "上海".
    assert any(word in speech.lower() for word in ("tomorrow", "sunny", "cloudy", "°c", "degrees"))


def test_strip_leading_wakeword_one_shot() -> None:
    """One-Shot utterances strip leading wakeword only when a command follows."""
    from custom_components.llm_gateway.conversation import strip_leading_wakeword

    assert strip_leading_wakeword("Alexa 关掉卧室灯") == "关掉卧室灯"
    assert strip_leading_wakeword("Alexa, turn off the bedroom light") == "turn off the bedroom light"
    assert strip_leading_wakeword("Hey Alexa，卧室现在几度？") == "卧室现在几度？"
    assert strip_leading_wakeword("Alexa") == "Alexa"
    assert strip_leading_wakeword("卧室现在几度？") == "卧室现在几度？"


async def test_followup_filler_noise_ignored_silently(
    hass, aioclient_mock, mock_config_entry
) -> None:
    """Brief filler/noise during an active clarifying frame exits silently without error."""
    from custom_components.llm_gateway.dialogue import (
        DialogueFrameStack,
        dialogue_pending_key,
    )

    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-instruct"}]})
    agent_id = await _setup_agent(
        hass,
        mock_config_entry,
        {CONF_LLM_HASS_API: "assist"},
    )
    entry = mock_config_entry
    agent = conversation.async_get_agent(hass, agent_id)
    assert agent is not None
    stack = DialogueFrameStack()
    frame = dialogue_frame_from_route("f-1", decide_route("What's tomorrow's weather?"))
    assert frame is not None
    stack.push(frame)
    conv_id = "conv-followup-noise"
    pending_key = dialogue_pending_key(conv_id, "", entry.entry_id)
    agent._dialogue_frames[pending_key] = stack

    res = await conversation.async_converse(
        hass, "嗯。", conv_id, Context(), agent_id=agent_id
    )
    assert res.response.speech["plain"]["speech"] == "好的。"
    assert res.continue_conversation is False
    assert pending_key not in agent._dialogue_frames
