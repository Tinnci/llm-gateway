"""Tests for bounded Turn context composition."""

from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from custom_components.llm_gateway.context import (
    ContextSlice,
    ExistingContextContributor,
    MemoryContextContributor,
    StaticContextContributor,
    TimeContextContributor,
    TurnContextComposer,
    TurnContextRequest,
)
from custom_components.llm_gateway.memory import FactWrite, VoiceMemory


async def test_composer_preserves_existing_context_and_bounds_injections() -> None:
    composition = await TurnContextComposer().async_compose(
        TurnContextRequest(None, "fast", "general", budget_chars=5),
        (
            ExistingContextContributor(["HA context"]),
            StaticContextContributor("contract", "1234", priority=100),
            StaticContextContributor("memory", "abcdef", priority=50),
        ),
    )

    assert [item.id for item in composition.slices] == [
        "ha_llm_data",
        "contract",
        "memory",
    ]
    assert composition.slices[0].preexisting is True
    assert [item.content for item in composition.injected] == ["1234", "a"]
    assert composition.truncated == ("memory",)


async def test_composer_deduplicates_equal_content() -> None:
    class DuplicateContributor:
        async def async_get_context(self, _request):
            return ContextSlice("duplicate", "test", "same", 1)

    composition = await TurnContextComposer().async_compose(
        TurnContextRequest("conversation", "mid", "general"),
        (
            StaticContextContributor("first", "same", priority=2),
            DuplicateContributor(),
        ),
    )

    assert [item.id for item in composition.slices] == ["first"]
    assert composition.skipped == ("duplicate",)


async def test_composer_deduplicates_individual_preexisting_system_messages() -> None:
    contract = "Speak concisely in Chinese."
    composition = await TurnContextComposer().async_compose(
        TurnContextRequest("conv-1", "fast", "general", budget_chars=50),
        (
            ExistingContextContributor(["HA base prompt", contract]),
            StaticContextContributor("voice_response_contract", contract, priority=100),
            StaticContextContributor("extra", "ok", priority=50),
        ),
    )

    assert [item.id for item in composition.slices] == ["ha_llm_data", "extra"]
    assert composition.skipped == ("voice_response_contract",)
    assert composition.trace_attrs()["budget_chars"] == len("ok")


async def test_composer_truncates_at_line_boundary_and_keeps_xml_closed() -> None:
    multiline = "line one\nline two\nline three"
    xml_block = (
        "<system-reminder>\n"
        "Current local time: 2026-12-05T10:50+08:00\n"
        "Extra detail line that should be dropped\n"
        "</system-reminder>"
    )
    composition = await TurnContextComposer().async_compose(
        TurnContextRequest("conv-1", "fast", "general", budget_chars=120),
        (
            StaticContextContributor("time_context", xml_block, priority=90),
            StaticContextContributor("memory", multiline, priority=50),
        ),
    )

    time_slice = next(s for s in composition.slices if s.id == "time_context")
    assert time_slice.content.startswith("<system-reminder>\n")
    assert time_slice.content.endswith("\n</system-reminder>")

    # Multi-line truncation cuts cleanly between lines, never mid-line
    composition2 = await TurnContextComposer().async_compose(
        TurnContextRequest("conv-1", "fast", "general", budget_chars=20),
        (StaticContextContributor("memory", multiline, priority=50),),
    )
    assert composition2.injected[0].content == "line one\nline two"
    assert composition2.truncated == ("memory",)


async def test_memory_contributor_skip_session_turns_does_not_leak_default(
    hass,
) -> None:
    memory = VoiceMemory(hass, "entry-context")
    memory._store.async_save = AsyncMock()
    await memory.async_upsert_fact(FactWrite("room", "卧室", "global", "t1"))
    await memory.async_record_turn(None, "默认历史", "默认回答")
    await memory.async_record_turn("conv-2", "当前历史", "当前回答")

    contributor = MemoryContextContributor(memory, skip_session_turns=True)
    result = await contributor.async_get_context(
        TurnContextRequest("conv-2", "fast", "general_conversation")
    )

    assert result is not None
    assert "卧室" in result.content
    assert "默认历史" not in result.content
    assert "当前历史" not in result.content


async def test_time_context_uses_minute_precision_and_skips_routine_refresh() -> None:
    state: dict[str, dict[str, object]] = {
        "conv-time": {"prev_user_turn_iso": "2026-12-05T10:45:37+08:00"}
    }
    fixed_now = datetime(2026, 12, 5, 10, 50, 42, tzinfo=ZoneInfo("Asia/Shanghai"))
    contributor = TimeContextContributor(
        None,
        state,
        refresh_interval_ms=600_000,
        now_provider=lambda: fixed_now,
    )

    first = await contributor.async_get_context(
        TurnContextRequest("conv-time", "fast", "home_control")
    )
    assert first is not None
    assert "2026-12-05T10:50+08:00" in first.content
    assert ":42" not in first.content
    assert "2026-12-05T10:45+08:00" in first.content
    assert ":37" not in first.content

    # Routine follow-up turns within refresh interval do not re-inject time block
    for task_type in ("home_control", "home_state", "general_conversation"):
        skipped = await contributor.async_get_context(
            TurnContextRequest("conv-time", "fast", task_type)
        )
        assert skipped is None

    # Time/weather-sensitive turns refresh cleanly with minute-level elapsed
    refreshed = await contributor.async_get_context(
        TurnContextRequest("conv-time", "fast", "weather_forecast_query")
    )
    assert refreshed is not None
    assert "<1m ago" in refreshed.content
    assert "0s" not in refreshed.content
