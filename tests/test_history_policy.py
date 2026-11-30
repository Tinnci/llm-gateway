"""Tests for model-visible history bounding."""

from __future__ import annotations

from dataclasses import dataclass, field

from homeassistant.helpers.llm import ToolResult

from custom_components.llm_gateway.history_policy import (
    bound_model_messages,
    content_to_messages,
)


@dataclass(slots=True)
class _Call:
    id: str
    tool_name: str = "search_web"
    tool_args: dict = field(default_factory=lambda: {"query": "x"})


@dataclass(slots=True)
class _Item:
    role: str
    content: str | None = None
    tool_calls: list[_Call] | None = None
    tool_call_id: str | None = None
    result: ToolResult | None = None


def _conversation(turns: int):
    """Build a user/assistant ping-pong with one tool transaction mid-way."""
    items: list[_Item] = [_Item("system", "base prompt")]
    for i in range(turns):
        items.append(_Item("user", f"u{i}"))
        if i == 1:
            items.append(_Item("assistant", None, tool_calls=[_Call("c1")]))
            items.append(
                _Item(
                    "tool_result",
                    tool_call_id="c1",
                    result=ToolResult(data={"ok": True}),
                )
            )
        items.append(_Item("assistant", f"a{i}"))
    return items


def test_short_conversation_passes_through_unbounded():
    messages = content_to_messages(_conversation(3))
    bounded, elided = bound_model_messages(messages, max_messages=40)

    assert elided == 0
    assert bounded == messages


def test_long_conversation_trimmed_with_digest_note():
    messages = content_to_messages(_conversation(30))
    total_non_system = sum(1 for m in messages if m["role"] != "system")
    bounded, elided = bound_model_messages(messages, max_messages=20)

    assert 0 < elided < total_non_system
    digest = [m for m in bounded if "omitted" in (m.get("content") or "")]
    assert len(digest) == 1
    assert str(elided) in digest[0]["content"]
    assert bounded[-1] == messages[-1]
    # Non-system history is actually trimmed to <= max_messages!
    kept_non_system = [m for m in bounded if m["role"] != "system"]
    assert len(kept_non_system) <= 20
    # System blocks always retained.
    assert bounded[0] == messages[0]


def test_tool_transaction_never_split():
    # Put the tool transaction near the window boundary so bounding cannot split it.
    items: list[_Item] = [_Item("system", "base prompt")]
    for i in range(20):
        items.append(_Item("user", f"u{i}"))
        if i == 15:
            items.append(_Item("assistant", None, tool_calls=[_Call("c1")]))
            items.append(
                _Item(
                    "tool_result",
                    tool_call_id="c1",
                    result=ToolResult(data={"ok": True, "blob": "z" * 400}),
                )
            )
        items.append(_Item("assistant", f"a{i}"))
    messages = content_to_messages(items)
    bounded, _elided = bound_model_messages(messages, max_messages=14)

    call_index = next(i for i, m in enumerate(bounded) if m.get("tool_calls"))
    assert bounded[call_index + 1]["role"] == "tool"
    assert bounded[call_index + 1]["tool_call_id"] == "c1"
    # Prior-turn verbose tool blob is compacted without losing linkage.
    assert "omitted" in bounded[call_index + 1]["content"]


def test_min_recent_floor_respected():
    messages = content_to_messages(_conversation(40))
    bounded, elided = bound_model_messages(messages, max_messages=10, min_recent=12)

    kept = [m for m in bounded if m["role"] != "system"]
    kept = [m for m in kept if "omitted" not in (m.get("content") or "")]
    assert elided > 0
    assert len(kept) >= 12


def test_converter_matches_legacy_shape():
    messages = content_to_messages(_conversation(2))
    assistant_with_call = next(m for m in messages if m.get("tool_calls"))
    assert assistant_with_call["tool_calls"][0]["function"]["name"] == "search_web"
    assert assistant_with_call["tool_calls"][0]["id"] == "c1"


def test_strip_prior_tool_turns_keeps_active_turn_intact():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "turn1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "todo_get_items", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "{\"error\": \"HomeAssistantError\"}"},
        {"role": "assistant", "content": "模型服务暂时没有响应，请稍后再试。"},
        {"role": "user", "content": "turn2"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "todo_get_items", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t2", "content": "{\"ok\": true}"},
    ]
    bounded, _ = bound_model_messages(
        messages,
        strip_prior_tool_turns=True,
        drop_error_speeches=("模型服务暂时没有响应，请稍后再试。",),
    )
    assert [m["role"] for m in bounded] == ["system", "user", "user", "assistant", "tool"]
    assert bounded[-1]["tool_call_id"] == "t2"
