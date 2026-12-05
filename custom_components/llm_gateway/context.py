"""Bounded, reconstructable context composition for model-backed voice turns."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .memory import VoiceMemory

DEFAULT_CONTEXT_BUDGET_CHARS = 6000


@dataclass(frozen=True, slots=True)
class TurnContextRequest:
    """Facts contributors may use to decide whether context is relevant."""

    conversation_id: str | None
    route_kind: str
    task_type: str
    area_id: str = ""
    budget_chars: int = DEFAULT_CONTEXT_BUDGET_CHARS


@dataclass(frozen=True, slots=True)
class ContextSlice:
    """One provenance-bearing context fragment."""

    id: str
    source: str
    content: str
    priority: int
    evidence_ids: tuple[str, ...] = ()
    preexisting: bool = False
    dedup_entries: tuple[str, ...] = ()


class ContextContributor(Protocol):
    """Adapter that contributes at most one bounded context slice."""

    async def async_get_context(
        self, request: TurnContextRequest
    ) -> ContextSlice | None:
        """Return relevant context without mutating the chat log."""


@dataclass(frozen=True, slots=True)
class ContextComposition:
    """Selected context plus enough evidence to explain its assembly."""

    slices: tuple[ContextSlice, ...]
    skipped: tuple[str, ...] = ()
    truncated: tuple[str, ...] = ()

    @property
    def injected(self) -> tuple[ContextSlice, ...]:
        return tuple(item for item in self.slices if not item.preexisting)

    def trace_attrs(self, *, include_content: bool = False) -> dict[str, object]:
        return {
            "budget_chars": sum(len(item.content) for item in self.injected),
            "slices": [
                {
                    "id": item.id,
                    "source": item.source,
                    "priority": item.priority,
                    "chars": len(item.content),
                    "evidence_ids": list(item.evidence_ids),
                    "preexisting": item.preexisting,
                    **({"content": item.content} if include_content else {}),
                }
                for item in self.slices
            ],
            "skipped": list(self.skipped),
            "truncated": list(self.truncated),
        }


class ExistingContextContributor:
    """Expose HA-provided model context without injecting a second copy."""

    def __init__(self, system_messages: list[str]) -> None:
        self._messages = tuple(
            item.strip()
            for item in system_messages
            if isinstance(item, str) and item.strip()
        )
        self._content = "\n\n".join(self._messages)

    async def async_get_context(
        self, _request: TurnContextRequest
    ) -> ContextSlice | None:
        if not self._content:
            return None
        return ContextSlice(
            id="ha_llm_data",
            source="home_assistant",
            content=self._content,
            priority=1000,
            evidence_ids=("chat_log:system",),
            preexisting=True,
            dedup_entries=self._messages,
        )


class StaticContextContributor:
    """Provide one fixed, high-priority voice contract."""

    def __init__(self, slice_id: str, content: str, *, priority: int = 100) -> None:
        self._slice = ContextSlice(
            id=slice_id,
            source="llm_gateway",
            content=content,
            priority=priority,
            evidence_ids=(f"static:{slice_id}",),
        )

    async def async_get_context(self, _request: TurnContextRequest) -> ContextSlice:
        return self._slice


class MemoryContextContributor:
    """Project bounded local session memory into relevant model turns."""

    def __init__(
        self,
        memory: VoiceMemory,
        *,
        guest_mode: bool = False,
        skip_session_turns: bool = False,
    ) -> None:
        self._memory = memory
        self._guest_mode = guest_mode
        self._skip_session_turns = skip_session_turns

    async def async_get_context(
        self, request: TurnContextRequest
    ) -> ContextSlice | None:
        content = self._memory.build_context(
            request.conversation_id,
            task_type=request.task_type,
            area_id=request.area_id,
            guest_mode=self._guest_mode,
            include_session_turns=not self._skip_session_turns,
        )
        if not content:
            return None
        return ContextSlice(
            id="session_memory",
            source="voice_memory",
            content=content,
            priority=50,
            evidence_ids=(f"session:{request.conversation_id or 'entry'}",),
        )


def _format_compact_elapsed(seconds: float) -> str:
    total_minutes = max(0, int(seconds) // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m"
    return "<1m"


def _format_minute_iso(value: str) -> str:
    try:
        return datetime.fromisoformat(value).isoformat(timespec="minutes")
    except ValueError:
        return value


_XML_WRAPPER_RE = re.compile(
    r"^(<([a-zA-Z0-9_-]+)>)\n(.*)\n(</\2>)$",
    re.DOTALL,
)


def _truncate_xml_block(text: str, limit: int) -> str | None:
    match = _XML_WRAPPER_RE.match(text.strip())
    if not match:
        return None
    open_tag, _tag_name, inner, close_tag = match.groups()
    wrapper_overhead = len(open_tag) + 1 + len(close_tag)
    if wrapper_overhead > limit:
        return ""
    inner_limit = limit - wrapper_overhead - 1
    if inner_limit <= 0:
        candidate = f"{open_tag}\n{close_tag}"
        return candidate if len(candidate) <= limit else ""
    truncated_inner = _truncate_lines(inner, inner_limit)
    return f"{open_tag}\n{truncated_inner}\n{close_tag}" if truncated_inner else ""


def _truncate_at_line_boundary(text: str, limit: int) -> str:
    """Truncate text without cutting mid-line or leaving broken XML tags."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    if (xml_truncated := _truncate_xml_block(text, limit)) is not None:
        return xml_truncated
    if "\n" not in text:
        head = text[:limit]
        if "<" in text and head.rfind("<") > head.rfind(">"):
            return head[: head.rfind("<")].rstrip()
        return head
    return _truncate_lines(text, limit)


def _truncate_lines(text: str, limit: int) -> str:
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        addition = len(line) + (1 if kept else 0)
        if used + addition > limit:
            break
        kept.append(line)
        used += addition
    return "\n".join(kept).rstrip()


class TimeContextContributor:
    """Inject KV-cache-friendly wall clock, timezone policy, and elapsed duration."""

    _TIME_SENSITIVE_TYPES = frozenset(
        {
            "list_management",
            "timer_control",
            "weather_forecast_query",
            "time_query",
            "calendar_query",
            "schedule_query",
        }
    )

    def __init__(
        self,
        hass: HomeAssistant | None,
        state_store: dict[str, dict[str, Any]],
        *,
        refresh_interval_ms: int = 600_000,
        now_provider: object | None = None,
    ) -> None:
        self._hass = hass
        self._state_store = state_store
        self._refresh_interval_ms = max(0, int(refresh_interval_ms))
        self._now_provider = now_provider

    def _resolve_timezone_name(self) -> str:
        if self._hass is not None:
            tz_name = getattr(getattr(self._hass, "config", None), "time_zone", None)
            if isinstance(tz_name, str) and tz_name.strip():
                return tz_name.strip()
        return "Asia/Shanghai"

    async def async_get_context(
        self, request: TurnContextRequest
    ) -> ContextSlice | None:
        from .calendar_tools import format_lunar_date

        sess_key = request.conversation_id or "__default__"
        bucket = self._state_store.setdefault(sess_key, {})
        now_mono_ms = time.monotonic() * 1000.0
        last_inject_ms = bucket.get("last_inject_mono_ms")
        force_refresh = (
            request.task_type in self._TIME_SENSITIVE_TYPES
            or last_inject_ms is None
            or bool(bucket.get("force_refresh_next"))
        )
        if (
            not force_refresh
            and self._refresh_interval_ms > 0
            and last_inject_ms is not None
            and (now_mono_ms - last_inject_ms) < self._refresh_interval_ms
        ):
            bucket["last_msg_mono_ms"] = now_mono_ms
            return None

        tz_name = self._resolve_timezone_name()
        try:
            tz = ZoneInfo(tz_name)
        except Exception:  # noqa: BLE001
            tz = ZoneInfo("Asia/Shanghai")
            tz_name = "Asia/Shanghai"

        now_dt = (
            self._now_provider()
            if callable(self._now_provider)
            else datetime.now(tz=UTC).astimezone(tz)
        )
        prev_msg_ms = bucket.get("last_msg_mono_ms")
        elapsed_str = (
            _format_compact_elapsed(max(0.0, (now_mono_ms - prev_msg_ms) / 1000.0))
            if prev_msg_ms is not None
            else "unavailable"
        )
        prev_turn_iso = bucket.get("prev_user_turn_iso")
        prev_line = (
            f"Previous user turn: {_format_minute_iso(prev_turn_iso)} "
            f"({elapsed_str} ago)\n"
            if isinstance(prev_turn_iso, str) and prev_turn_iso
            else f"Elapsed since previous message: {elapsed_str}\n"
        )
        bucket["last_inject_mono_ms"] = now_mono_ms
        bucket["last_msg_mono_ms"] = now_mono_ms
        bucket["force_refresh_next"] = False

        weekday = now_dt.strftime("%A")
        lunar_str = format_lunar_date(now_dt.date())
        reading = (
            "<system-reminder>\n"
            f"Current local time: {now_dt.isoformat(timespec='minutes')} ({tz_name}, {weekday})\n"
            f"Chinese lunar date: 农历{lunar_str}\n"
            f"Home timezone is {tz_name}; interpret unqualified relative dates and times ('今晚', '明天', '半小时后') in {tz_name}.\n"
            f"{prev_line}"
            "</system-reminder>"
        )
        return ContextSlice(
            id="time_context",
            source="time_context",
            content=reading,
            priority=90,
            evidence_ids=(f"clock:{tz_name}",),
        )


class TurnContextComposer:
    """Select, deduplicate and bound model-visible context in fixed order."""

    async def async_compose(
        self,
        request: TurnContextRequest,
        contributors: tuple[ContextContributor, ...],
    ) -> ContextComposition:
        candidates = [
            item
            for contributor in contributors
            if (item := await contributor.async_get_context(request)) is not None
        ]
        candidates.sort(key=lambda item: item.priority, reverse=True)
        selected: list[ContextSlice] = []
        skipped: list[str] = []
        truncated: list[str] = []
        seen: set[str] = set()
        remaining = max(0, request.budget_chars)
        for item in candidates:
            normalized = item.content.strip()
            if not normalized or normalized in seen:
                skipped.append(item.id)
                continue
            seen.add(normalized)
            for entry in item.dedup_entries:
                if entry:
                    seen.add(entry)
            if item.preexisting:
                selected.append(item)
                continue
            if remaining <= 0:
                skipped.append(item.id)
                continue
            content = _truncate_at_line_boundary(item.content, remaining)
            if not content:
                skipped.append(item.id)
                continue
            if len(content) < len(item.content):
                truncated.append(item.id)
            selected.append(
                ContextSlice(
                    id=item.id,
                    source=item.source,
                    content=content,
                    priority=item.priority,
                    evidence_ids=item.evidence_ids,
                    preexisting=item.preexisting,
                )
            )
            remaining -= len(content)
        return ContextComposition(
            slices=tuple(selected),
            skipped=tuple(skipped),
            truncated=tuple(truncated),
        )
