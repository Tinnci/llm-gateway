"""Model-visible history bounding for voice turns.

The HA chat log stays complete for humans; only the projection sent to the
provider is bounded — the same split dsh draws between its append-only
session log and the shadow-compacted model surface. Bounding is purely
structural: a message-count window that never splits an assistant tool-call
from its trailing tool results, plus one synthetic digest system note so the
model knows context was elided. There is no summarization call, so bounding
adds zero latency to the voice path.

@module llm_gateway.history_policy
"""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.json import json_dumps

MAX_HISTORY_MESSAGES = 40
"""Upper bound on provider-visible messages per model call."""

MIN_RECENT_MESSAGES = 12
"""Recent tail always kept verbatim once trimming starts."""

MAX_HISTORY_CHARS = 12_000
"""Upper bound on total characters across retained non-system history messages."""

_DIGEST_TEMPLATE = (
    "[Earlier conversation omitted ({count} messages) to fit the voice turn "
    "budget; recent context follows.]"
)


def content_to_messages(content: list[Any]) -> list[dict[str, Any]]:
    """Convert HA chat-log content into OpenAI chat-completions messages."""
    messages: list[dict[str, Any]] = []
    for item in content:
        if item.role == "system":
            messages.append({"role": "system", "content": item.content})
        elif item.role == "user":
            messages.append({"role": "user", "content": item.content})
        elif item.role == "assistant":
            message: dict[str, Any] = {
                "role": "assistant",
                "content": item.content or "",
            }
            if item.tool_calls:
                message["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.tool_name,
                            "arguments": json_dumps(call.tool_args),
                        },
                    }
                    for call in item.tool_calls
                ]
            messages.append(message)
        elif item.role == "tool_result":
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.tool_call_id,
                    "content": json_dumps(item.result.data),
                }
            )
    return messages


def _is_system(message: dict[str, Any]) -> bool:
    return message.get("role") == "system"


def _is_tool_result(message: dict[str, Any]) -> bool:
    return message.get("role") == "tool"


def _message_char_len(message: dict[str, Any]) -> int:
    """Return approximate character weight of one non-system message."""
    total = len(str(message.get("content") or ""))
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if isinstance(fn, dict):
                total += len(str(fn.get("name") or ""))
                total += len(str(fn.get("arguments") or ""))
    return total


def strip_completed_tool_transactions(
    messages: list[dict[str, Any]],
    *,
    drop_error_speeches: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Drop prior-turn tool_calls/tool messages and transient error replies before the active turn."""
    last_user_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "user":
            last_user_idx = idx
            break
    if last_user_idx <= 0:
        return messages

    error_set = {s.strip() for s in drop_error_speeches if s.strip()}
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx >= last_user_idx:
            out.append(msg)
            continue
        role = msg.get("role")
        if role == "tool":
            continue
        if role == "assistant":
            text = str(msg.get("content") or "").strip()
            if error_set and text in error_set:
                continue
            if msg.get("tool_calls"):
                if not text:
                    continue
                out.append({k: v for k, v in msg.items() if k != "tool_calls"})
                continue
        out.append(msg)
    return out


def bound_model_messages(
    messages: list[dict[str, Any]],
    *,
    max_messages: int = MAX_HISTORY_MESSAGES,
    min_recent: int = MIN_RECENT_MESSAGES,
    max_chars: int = MAX_HISTORY_CHARS,
    strip_prior_tool_turns: bool = False,
    drop_error_speeches: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], int]:
    """Bound provider-visible messages, returning them plus the elided count.

    System messages are always retained. Trimming keeps the most recent
    non-system tail bounded by both message count and character budget, and
    never orphans a ``tool`` message away from the assistant ``tool_calls``
    entry it answers: if the window would open between them, the orphaned tool
    results are dropped with the older span. A digest system note marks the
    elision point.
    """
    if strip_prior_tool_turns or drop_error_speeches:
        messages = strip_completed_tool_transactions(
            messages,
            drop_error_speeches=drop_error_speeches,
        )
    messages = _compact_prior_tool_results(messages)
    non_system = [index for index, m in enumerate(messages) if not _is_system(m)]
    if not non_system:
        return messages, 0

    overflow = len(non_system) - max_messages
    if overflow > 0:
        keep = max(min_recent, len(non_system) - overflow)
        first_kept = non_system[len(non_system) - keep]
    else:
        first_kept = non_system[0]

    # Never open the window between an assistant tool-call entry and the
    # tool results answering it: an orphaned `tool` message would reference
    # a call the model can no longer see. Advance past such strays.
    while first_kept < len(messages) and _is_tool_result(messages[first_kept]):
        first_kept += 1

    # Enforce total non-system character budget while always preserving the
    # active turn (from the last user message onward, or the final non-system
    # message if no user message is present).
    if max_chars > 0:
        last_user_idx = next(
            (idx for idx in reversed(non_system) if messages[idx].get("role") == "user"),
            non_system[-1],
        )
        kept_positions = [idx for idx in non_system if idx >= first_kept]
        total_chars = sum(_message_char_len(messages[idx]) for idx in kept_positions)
        pos = 0
        while (
            total_chars > max_chars
            and pos + 1 < len(kept_positions)
            and kept_positions[pos] < last_user_idx
        ):
            total_chars -= _message_char_len(messages[kept_positions[pos]])
            pos += 1
            while (
                pos + 1 < len(kept_positions)
                and kept_positions[pos] < last_user_idx
                and _is_tool_result(messages[kept_positions[pos]])
            ):
                total_chars -= _message_char_len(messages[kept_positions[pos]])
                pos += 1
        if kept_positions:
            first_kept = kept_positions[pos]
            while first_kept < len(messages) and _is_tool_result(messages[first_kept]):
                first_kept += 1

    elided = sum(1 for index in range(first_kept) if not _is_system(messages[index]))
    if elided <= 0:
        return messages, 0

    digest = {
        "role": "system",
        "content": _DIGEST_TEMPLATE.format(count=elided),
    }
    kept_prefix = [m for m in messages[:first_kept] if _is_system(m)]
    bounded = [*kept_prefix, digest, *messages[first_kept:]]
    return bounded, elided


def _compact_prior_tool_results(
    messages: list[dict[str, Any]],
    *,
    max_tool_chars: int = 240,
) -> list[dict[str, Any]]:
    """Collapse verbose tool outputs from earlier turns while keeping the latest turn intact."""
    last_user_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "user":
            last_user_idx = idx
            break
    if last_user_idx <= 0:
        return messages

    changed = False
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if (
            idx < last_user_idx
            and msg.get("role") == "tool"
            and isinstance(msg.get("content"), str)
            and len(msg["content"]) > max_tool_chars
        ):
            out.append(
                {
                    **msg,
                    "content": "[Prior tool result omitted to keep voice context bounded]",
                }
            )
            changed = True
        else:
            out.append(msg)
    return out if changed else messages


def bounded_chat_messages(
    content: list[Any],
    *,
    max_messages: int = MAX_HISTORY_MESSAGES,
    min_recent: int = MIN_RECENT_MESSAGES,
    max_chars: int = MAX_HISTORY_CHARS,
) -> tuple[list[dict[str, Any]], int]:
    """Convert chat-log content and bound it in one step."""
    return bound_model_messages(
        content_to_messages(content),
        max_messages=max_messages,
        min_recent=min_recent,
        max_chars=max_chars,
    )
