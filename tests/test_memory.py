"""Tests for bounded local voice memory."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from custom_components.llm_gateway.const import TOOL_LOOP_GUARD_SPEECH
from custom_components.llm_gateway.memory import (
    SESSION_TTL,
    FactWrite,
    VoiceMemory,
)


async def test_memory_summarizes_evicted_turns_and_keeps_six_raw(hass) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_save = AsyncMock()

    for index in range(8):
        await memory.async_record_turn(
            "conversation-1", f"用户-{index}", f"回答-{index}"
        )

    session = memory.snapshot()["sessions"][0]
    assert session["summary"] == "用户-0；用户-1"
    assert [turn["user"] for turn in session["turns"]] == [
        "用户-2",
        "用户-3",
        "用户-4",
        "用户-5",
        "用户-6",
        "用户-7",
    ]


async def test_memory_uses_entry_scoped_session_without_conversation_id(hass) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_save = AsyncMock()

    await memory.async_record_turn(None, "打开灯", "已打开。")

    assert "打开灯" in memory.build_context(None)
    assert memory.snapshot()["sessions"][0]["conversation_id"] == "entry-memory"


async def test_structured_facts_are_relevant_bounded_and_superseded(hass) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_save = AsyncMock()

    await memory.async_upsert_fact(
        FactWrite("night_brightness", "10%", "intent:light", "turn-1")
    )
    replacement = await memory.async_upsert_fact(
        FactWrite("night_brightness", "15%", "intent:light", "turn-2")
    )
    await memory.async_upsert_fact(
        FactWrite("favorite_temperature", "24℃", "intent:climate", "turn-3")
    )

    assert replacement.supersedes == "turn-1"
    light_facts = memory.relevant_facts(task_type="light_control")
    assert [fact.value for fact in light_facts] == ["15%"]
    assert "24℃" not in memory.build_context(None, task_type="light_control")


async def test_legacy_string_fact_is_loaded_with_evidence(hass) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_load = AsyncMock(return_value={"facts": ["夜间灯光 10%"]})

    await memory.async_load()

    fact = memory.snapshot()["facts"][0]
    assert fact["value"] == "夜间灯光 10%"
    assert fact["evidence_turn_id"] == "legacy_store"


async def test_build_context_skip_session_turns_does_not_leak_default_session(
    hass,
) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_save = AsyncMock()

    await memory.async_upsert_fact(
        FactWrite("preferred_temp", "24℃", "global", "turn-fact")
    )
    await memory.async_record_turn(None, "默认会话打开灯", "默认已打开。")
    await memory.async_record_turn("conv-1", "会话1打开风扇", "会话1已打开。")

    context = memory.build_context("conv-1", include_session_turns=False)

    assert "24℃" in context
    assert "默认会话打开灯" not in context
    assert "会话1打开风扇" not in context


async def test_build_context_prunes_expired_sessions_before_injection(hass) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_save = AsyncMock()

    await memory.async_record_turn("conv-expired", "打开灯", "已打开。")
    expired_at = (datetime.now(UTC) - SESSION_TTL - timedelta(minutes=1)).isoformat()
    memory._sessions["conv-expired"].updated_at = expired_at

    assert memory.build_context("conv-expired") == ""
    assert "conv-expired" not in memory._sessions


async def test_memory_debounces_turn_saves_and_flushes_cleanly(hass) -> None:
    memory = VoiceMemory(hass, "entry-memory", save_delay_s=15.0)
    memory._store.async_save = AsyncMock()
    memory._store.async_delay_save = MagicMock()

    await memory.async_record_turn("conv-1", "打开灯", "已打开。")

    memory._store.async_delay_save.assert_called_once()
    memory._store.async_save.assert_not_awaited()

    await memory.async_flush()
    memory._store.async_save.assert_awaited_once()

    await memory.async_flush()
    memory._store.async_save.assert_awaited_once()

    await memory.async_record_turn("conv-1", "关闭灯", "已关闭。")
    await memory.async_clear_session(clear_all=True)
    assert memory._store.async_save.await_count == 2


async def test_unstable_failure_markers_sanitize_blocked_and_loop_guard_turns(
    hass,
) -> None:
    memory = VoiceMemory(hass, "entry-memory")
    memory._store.async_save = AsyncMock()

    failures = (
        "这个请求不允许执行该工具。",
        "这个操作我还不能本地执行。",
        "抱歉，刚才未能实际执行这个操作。",
        TOOL_LOOP_GUARD_SPEECH,
    )
    for idx, reply in enumerate(failures):
        await memory.async_record_turn("conv-fail", f"请求-{idx}", reply)

    context = memory.build_context("conv-fail")
    for reply in failures:
        assert reply not in context
    assert context.count("上一轮回答失败，不能当作事实引用。") == len(failures)
