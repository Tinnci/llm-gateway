"""Tests for Phase 1 & Phase 2 spatiotemporal, calendar, routing, and persistence fixes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components import conversation
from homeassistant.core import Context

from custom_components.llm_gateway.calendar_tools import (
    format_lunar_date,
    gregorian_to_lunar,
    nearest_solar_term,
    try_answer_local_time_calendar,
)
from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.const import GATEWAY_ERROR_SPEECH
from custom_components.llm_gateway.conversation import (
    _apply_search_offer_followup,
    _filter_visible_tools,
    _fix_homophone_device_aliases,
)
from custom_components.llm_gateway.household_capabilities import parse_household_candidate
from custom_components.llm_gateway.household_mode import HouseholdModeManager
from custom_components.llm_gateway.timer_tools import (
    compute_timer_remaining_seconds,
    resolve_timer_entity_id,
    resolve_timer_entity_ids,
)
from custom_components.llm_gateway.todo_tools import resolve_todo_entity_id
from tests.test_conversation import MODELS_URL, _setup_agent

CST = timezone(timedelta(hours=8))


def test_lunar_calendar_2026_11_29_and_solar_term():
    dt = datetime(2026, 11, 29, 19, 30, 0, tzinfo=CST)
    assert gregorian_to_lunar(dt.date()) == (2026, 10, 21, False)
    assert format_lunar_date(dt.date()) == "十月廿一"

    name, term_dt, lunar_str, next_name, next_dt = nearest_solar_term(dt.date())
    assert name == "小雪"
    assert (term_dt.month, term_dt.day) == (11, 22)
    assert lunar_str == "十月十四"
    assert next_name == "大雪"
    assert next_dt is not None and (next_dt.month, next_dt.day) == (12, 7)

    lunar_ans = try_answer_local_time_calendar("今天的农历日期是多少？", dt)
    assert lunar_ans is not None and "十月廿一" in lunar_ans

    term_ans = try_answer_local_time_calendar(
        "离得最近的一个节气是什么时候？它的农历日期和公历日期分别是什么？",
        dt,
    )
    assert term_ans is not None and "小雪" in term_ans and "大雪" in term_ans

    prev_ans = try_answer_local_time_calendar(
        "上一个对话的时间是什么时候？",
        dt,
        prev_turn_dt=datetime(2026, 11, 29, 19, 25, 0, tzinfo=CST),
    )
    assert prev_ans is not None and "19:25:00" in prev_ans and "5分钟" in prev_ans

    # Exclusions must not hijack timers, tomorrow lunar questions, or external politics
    assert try_answer_local_time_calendar("设置一个5分钟的计时器", dt) is None
    assert try_answer_local_time_calendar("明天农历初几？", dt) is None
    assert try_answer_local_time_calendar("现在悉尼的总督是谁？", dt) is None

    # Exact time wording matches deterministic clock fast-path
    clock_ans = try_answer_local_time_calendar("现在是什么时间？", dt)
    assert clock_ans is not None and "19:30" in clock_ans and "十月廿一" in clock_ans


def test_search_offer_followup_upgrades_to_external_search():
    chat_log = SimpleNamespace(
        content=[
            SimpleNamespace(role="user", content="现在悉尼的总督是谁？"),
            SimpleNamespace(role="assistant", content="我需要联网查询一下，需要我继续查询吗？"),
            SimpleNamespace(role="user", content="好的，请你继续查询。"),
        ]
    )
    base_route = decide_route("好的，请你继续查询。")
    upgraded = _apply_search_offer_followup("好的，请你继续查询。", chat_log, base_route)
    assert upgraded.task_family == "external_current_info"
    assert "search_web" in upgraded.allowed_tools


def test_todo_entity_resolution_prefers_todo_over_shopping():
    class _FakeStates:
        def __init__(self, ids):
            self._items = [
                SimpleNamespace(
                    entity_id=eid,
                    attributes={"friendly_name": "待办事项" if "dai_ban" in eid else "购物清单"},
                )
                for eid in ids
            ]

        def async_all(self, domain=None):
            if domain == "todo":
                return self._items
            return []

    fake_hass = SimpleNamespace(
        states=_FakeStates(["todo.gou_wu_qing_dan", "todo.dai_ban_shi_xiang"])
    )
    assert resolve_todo_entity_id(fake_hass, "待办清单上有什么？") == "todo.dai_ban_shi_xiang"
    assert resolve_todo_entity_id(fake_hass, "买牛奶加入购物清单") == "todo.gou_wu_qing_dan"


def test_homophone_fixup_rewrites_caiguangdeng_to_caiguangdeng():
    fake_hass = SimpleNamespace(
        states=SimpleNamespace(
            async_all=lambda domain=None: [
                SimpleNamespace(
                    entity_id="light.ke_ting_cai_guang_deng",
                    attributes={"friendly_name": "客厅彩光灯"},
                )
            ]
        )
    )
    assert _fix_homophone_device_aliases(fake_hass, "打开客厅采光灯") == "打开客厅彩光灯"


async def test_household_mode_persistence_reload(hass):
    rt1 = SimpleNamespace(guest_mode=False)
    mgr1 = HouseholdModeManager(hass, rt1, entry_id="test_entry_persist")
    await mgr1.async_load()
    res = await mgr1.async_set_mode("guest")
    assert res["ok"] is True
    assert rt1.guest_mode is True

    rt2 = SimpleNamespace(guest_mode=False)
    mgr2 = HouseholdModeManager(hass, rt2, entry_id="test_entry_persist")
    await mgr2.async_load()
    assert mgr2.current_mode == "guest"
    assert rt2.guest_mode is True
    res_awake = await mgr2.async_set_mode("awake")
    assert res_awake["ok"] is True
    assert rt2.guest_mode is False


async def test_capability_overview_and_empty_stream_fallback(
    hass, aioclient_mock, mock_config_entry
):
    aioclient_mock.get(
        MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]}
    )
    agent_id = await _setup_agent(hass, mock_config_entry, {})

    res_cap = await conversation.async_converse(
        hass, "你支持哪些工具调用？", None, Context(), agent_id=agent_id
    )
    speech_cap = res_cap.response.speech["plain"]["speech"]
    assert "搜索" in speech_cap or "控制" in speech_cap or "待办" in speech_cap

    async def empty_stream(**kwargs):
        if False:
            yield b""

    async def empty_completion(**kwargs):
        return SimpleNamespace(
            message={"role": "assistant", "content": ""},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with (
        patch(
            "custom_components.llm_gateway.conversation.async_stream_chat_completion_with_fallback",
            side_effect=empty_stream,
        ),
        patch(
            "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
            side_effect=empty_completion,
        ),
    ):
        res_empty = await conversation.async_converse(
            hass, "给我讲一个简短的笑话吧", None, Context(), agent_id=agent_id
        )

    assert res_empty.response.speech["plain"]["speech"] == GATEWAY_ERROR_SPEECH


def test_natural_todo_add_timer_prefer_active_and_fallback_tool_routing():
    cand_add = parse_household_candidate(
        "新建一个待办事项，就是需要检查后续的任务在今天需要完成。",
        "新建一个待办事项就是需要检查后续的任务在今天需要完成",
        lambda **kw: SimpleNamespace(**kw),
    )
    assert cand_add is not None
    assert cand_add.action == "todo_add"
    assert cand_add.target_hint == "检查后续的任务在今天需要完成"

    # Capability question must NOT hijack todo_list
    assert (
        parse_household_candidate(
            "检查你能够对代办清单做哪些操作。",
            "检查你能够对代办清单做哪些操作",
            lambda **kw: SimpleNamespace(**kw),
        )
        is None
    )

    cand_status = parse_household_candidate(
        "检查目前有没有活跃的计时器。",
        "检查目前有没有活跃的计时器",
        lambda **kw: SimpleNamespace(**kw),
    )
    assert cand_status is not None and cand_status.action == "timer_status"

    # Unmatched phrasing routes to list_management/mid with todo tools enabled (never tools=0)
    rd_unmatched = decide_route("帮我整理一下待办事项里的优先级")
    assert rd_unmatched.task_family == "list_management"
    assert rd_unmatched.route == "mid"
    visible = _filter_visible_tools(
        [
            {"type": "function", "function": {"name": "todo_get_items"}},
            {"type": "function", "function": {"name": "todo_add_item"}},
            {"type": "function", "function": {"name": "HassTurnOn"}},
        ],
        rd_unmatched,
    )
    assert {t["function"]["name"] for t in visible} == {"todo_get_items", "todo_add_item"}

    # Capability question routes to local_capability_overview even with 代办->待办 homophone
    fixed = _fix_homophone_device_aliases(SimpleNamespace(), "检查你能够对代办清单做哪些操作。")
    assert fixed == "检查你能够对待办清单做哪些操作。"
    assert decide_route(fixed).route == "local_capability_overview"

    # Timer resolution: prefer active/paused for cancel/status, idle for start, and live finishes_at math
    now_utc = datetime(2026, 11, 29, 12, 15, 0, tzinfo=UTC)
    t_idle = SimpleNamespace(
        entity_id="timer.household_timer",
        state="idle",
        attributes={"friendly_name": "家庭计时器", "duration": "0:00:00"},
    )
    t_active = SimpleNamespace(
        entity_id="timer.kitchen_timer",
        state="active",
        attributes={
            "friendly_name": "厨房计时器",
            "remaining": "0:03:00",
            "finishes_at": "2026-11-29T12:16:30+00:00",
        },
    )
    fake_hass = SimpleNamespace(
        states=SimpleNamespace(
            async_all=lambda domain=None: [t_idle, t_active] if domain == "timer" else [],
            get=lambda eid: {"timer.household_timer": t_idle, "timer.kitchen_timer": t_active}.get(eid),
        )
    )
    assert resolve_timer_entity_id(fake_hass, "", prefer_active=False) == "timer.household_timer"
    assert resolve_timer_entity_id(fake_hass, "", prefer_active=True) == "timer.kitchen_timer"
    assert resolve_timer_entity_ids(fake_hass, "所有", prefer_active=True, match_all=True) == [
        "timer.kitchen_timer"
    ]
    assert compute_timer_remaining_seconds(t_active, now_utc=now_utc) == 90


async def test_mark_external_tools_and_todo_status_sanitization_and_routing(
    hass, aioclient_mock, mock_config_entry
):
    from homeassistant.helpers import llm
    from custom_components.llm_gateway.search import mark_external_tool_calls
    from custom_components.llm_gateway.todo_tools import _exec_todo_get

    calls = mark_external_tool_calls(
        [
            llm.ToolInput(id="1", tool_name="todo_get_items", tool_args={}),
            llm.ToolInput(id="2", tool_name="timer_control", tool_args={"action": "status"}),
            llm.ToolInput(id="3", tool_name="render_ui_card", tool_args={"title": "t", "blocks": []}),
            llm.ToolInput(id="4", tool_name="roommind_get_status", tool_args={}),
            llm.ToolInput(id="5", tool_name="household_mode_set", tool_args={"mode": "quiet"}),
            llm.ToolInput(id="6", tool_name="household_announce", tool_args={"message": "hi"}),
            llm.ToolInput(id="7", tool_name="HassTurnOn", tool_args={"name": "lamp"}),
        ]
    )
    assert [c.external for c in calls] == [True, True, True, True, True, True, False]

    # Invalid LLM-passed status="all" must not be forwarded to HA todo.get_items
    seen_calls = []

    async def _fake_async_call(domain, service, data, **_kw):
        seen_calls.append((domain, service, dict(data)))
        return {"todo.dai_ban_shi_xiang": {"items": []}}

    fake_hass = SimpleNamespace(
        states=SimpleNamespace(
            async_all=lambda d=None: [
                SimpleNamespace(entity_id="todo.dai_ban_shi_xiang", attributes={"friendly_name": "待办事项"})
            ],
            get=lambda eid: SimpleNamespace(entity_id=eid, attributes={"friendly_name": "待办事项"}),
        ),
        services=SimpleNamespace(async_call=_fake_async_call),
        bus=SimpleNamespace(async_fire=lambda *_a, **_kw: None),
    )
    res_todo = await _exec_todo_get(
        fake_hass,
        {},
        SimpleNamespace(tool_args={"list_name": "待办事项", "status": "all"}),
    )
    assert res_todo["ok"] is True
    assert seen_calls == [("todo", "get_items", {"entity_id": "todo.dai_ban_shi_xiang"})]

    # Routing checks from 20:53-20:54 session
    assert decide_route("你能写入待办事项吗？").route == "local_capability_overview"
    assert decide_route("检查今天的待办事项。").route == "local_action"
    rd_order = decide_route("检查现有的所有待办事项的顺序。")
    assert rd_order.task_family == "list_management"
    assert rd_order.route == "mid"
    assert "todo_get_items" in rd_order.allowed_tools

    # Multi-turn empty non-streaming completion retries once with clean single-turn context
    aioclient_mock.get(MODELS_URL, json={"data": [{"id": "qwen/qwen3-next-80b-a3b-instruct"}]})
    agent_id = await _setup_agent(hass, mock_config_entry, {})
    call_msgs: list[list[dict]] = []

    async def _fake_completion(**kwargs):
        call_msgs.append(kwargs["messages"])
        if len(call_msgs) <= 2:
            # First turn succeeds; second turn's first attempt returns empty content
            if len(call_msgs) == 1:
                return SimpleNamespace(
                    message={"role": "assistant", "content": "第一轮回答。"},
                    provider={"name": "primary", "fallback_used": False},
                    attempts=[],
                )
            return SimpleNamespace(
                message={"role": "assistant", "content": "", "reasoning_content": "thinking"},
                provider={"name": "primary", "fallback_used": False},
                attempts=[],
            )
        return SimpleNamespace(
            message={"role": "assistant", "content": "干净重试成功。"},
            provider={"name": "primary", "fallback_used": False},
            attempts=[],
        )

    with patch(
        "custom_components.llm_gateway.conversation.async_chat_completion_with_fallback",
        side_effect=_fake_completion,
    ):
        r1 = await conversation.async_converse(hass, "给我讲一个简短笑话", None, Context(), agent_id=agent_id)
        r2 = await conversation.async_converse(
            hass, "再写一个简短祝福语", r1.conversation_id, Context(), agent_id=agent_id
        )

    assert r2.response.speech["plain"]["speech"] == "干净重试成功。"
    assert len(call_msgs) == 3
    assert len([m for m in call_msgs[2] if m.get("role") != "system"]) == 1

