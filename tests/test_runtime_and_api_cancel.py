"""Tests for bounded runtime state, entry unload flush, and API cancellation logs."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.llm_gateway import async_unload_entry
from custom_components.llm_gateway.api import LLMGatewayClient
from custom_components.llm_gateway.runtime import (
    BoundedSessionDict,
    DeepTaskManager,
    DeepTaskRecord,
    TurnController,
)


def test_bounded_session_dict_enforces_lru_capacity_and_ttl() -> None:
    now = 100.0
    state = BoundedSessionDict(max_entries=2, ttl_s=60.0, clock=lambda: now)
    assert isinstance(state, dict)

    state.setdefault("s1", {})["v"] = 1
    now += 10.0
    state.setdefault("s2", {})["v"] = 2
    # Touch s1 so s2 becomes least recently used
    _ = state["s1"]
    now += 10.0
    state.setdefault("s3", {})["v"] = 3

    assert set(state.keys()) == {"s1", "s3"}

    # Advance past TTL for s1 and s3
    now += 61.0
    state.setdefault("s4", {})["v"] = 4
    assert set(state.keys()) == {"s4"}


def test_turn_controller_bounds_cancelled_entries_by_capacity_and_ttl() -> None:
    now = 50.0
    controller = TurnController(
        max_cancelled=2, cancelled_ttl_s=30.0, clock=lambda: now
    )

    controller.start("t1")
    now += 5.0
    controller.start("t2")
    now += 5.0
    controller.start("t3")
    now += 5.0
    controller.start("t4")

    # Only the 2 most recently cancelled turns (t2, t3) remain
    assert list(controller._cancelled.keys()) == ["t2", "t3"]

    now += 35.0
    controller.start("t5")
    # t2 and t3 expired, only t4 was just cancelled
    assert list(controller._cancelled.keys()) == ["t4"]


def test_deep_task_manager_prunes_expired_and_excess_terminal_records() -> None:
    now = 1000.0
    hass = MagicMock()
    manager = DeepTaskManager(
        hass,
        MagicMock(),
        MagicMock(),
        dict,
        MagicMock(),
        max_records=2,
        record_ttl_s=100.0,
        wall_clock=lambda: now,
    )
    manager.records["old-done"] = DeepTaskRecord(
        id="old-done", request="r1", model="m", status="complete", created_at=800.0
    )
    manager.records["recent-done-1"] = DeepTaskRecord(
        id="recent-done-1", request="r2", model="m", status="complete", created_at=950.0
    )
    manager.records["recent-done-2"] = DeepTaskRecord(
        id="recent-done-2", request="r3", model="m", status="error", created_at=960.0
    )
    manager.records["active"] = DeepTaskRecord(
        id="active", request="r4", model="m", status="running", created_at=970.0
    )

    snap = manager.snapshot()
    ids = {item["id"] for item in snap}
    # old-done expired by TTL; recent-done-1 evicted by max_records=2; active kept
    assert ids == {"recent-done-2", "active"}


async def test_api_request_logs_warning_and_reraises_on_cancellation(caplog) -> None:
    class _CancellingContext:
        async def __aenter__(self) -> None:
            raise asyncio.CancelledError

        async def __aexit__(self, *_args: object) -> bool:
            return False

    session = MagicMock()
    session.request = MagicMock(return_value=_CancellingContext())
    session.post = MagicMock(return_value=_CancellingContext())
    client = LLMGatewayClient(session, "https://example.invalid/v1", "secret-api-key")

    with caplog.at_level(logging.WARNING):
        with pytest.raises(asyncio.CancelledError):
            await client.async_chat_completion(
                model="fast-model",
                messages=[{"role": "user", "content": "private user text"}],
                max_tokens=32,
                temperature=0.3,
                top_p=1.0,
            )

        with pytest.raises(asyncio.CancelledError):
            async for _frame in client.async_stream_chat_completion(
                model="stream-model",
                messages=[{"role": "user", "content": "private stream text"}],
                max_tokens=32,
                temperature=0.3,
                top_p=1.0,
            ):
                pass

    messages = [rec.getMessage() for rec in caplog.records]
    assert any(
        "Gateway request cancelled" in msg
        and "model=fast-model" in msg
        and "elapsed_s=" in msg
        for msg in messages
    )
    assert any(
        "Streaming chat completion cancelled" in msg
        and "model=stream-model" in msg
        and "elapsed_s=" in msg
        for msg in messages
    )
    combined = "\n".join(messages)
    assert "secret-api-key" not in combined
    assert "private user text" not in combined
    assert "private stream text" not in combined


async def test_unload_entry_flushes_memory_and_trace_store(hass) -> None:
    memory = SimpleNamespace(async_flush=AsyncMock())
    trace_store = SimpleNamespace(async_flush=AsyncMock())
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(memory=memory, trace_store=trace_store)
    )

    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        new_callable=AsyncMock,
        return_value=True,
    ) as unload:
        assert await async_unload_entry(hass, entry)

    memory.async_flush.assert_awaited_once()
    trace_store.async_flush.assert_awaited_once()
    unload.assert_awaited_once()
