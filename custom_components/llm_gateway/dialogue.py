"""Dialogue-state helpers for follow-up turns and user-visible interaction state."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from .capabilities import decide_route
from .static_context import COMMON_AREAS, state_metrics_from_text

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .capabilities import RouteDecision

DialogueRelation = Literal[
    "new_task",
    "slot_fill",
    "permission",
    "confirmation",
    "correction",
    "cancellation",
    "unresolved",
]
InteractionState = Literal[
    "captured",
    "classifying",
    "local_executing",
    "searching",
    "awaiting_user_info",
    "slot_filled",
    "confirming_high_risk",
    "blocked",
    "capability_missing",
    "done",
    "failed",
    "cancelled",
    "suspended",
]

_CANCEL_RE = re.compile(r"^(取消|不用了|算了|别查了|不要了|停|停止)[。！？!,.，\s]*$")
_SEARCH_PERMISSION_RE = re.compile(
    r"^(搜索一下|搜一下|查一下|可以|好的|行|联网查)[。！？!,.，\s]*$"
)
_CONFIRM_RE = re.compile(
    r"^(?:(?:是的|对的|没错|确认|就是它|对|是|嗯)[。！？!,.，\s]*)+$"
)
_LOCATION_ONLY_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9·\-\s]{2,18}[。！？!,.，\s]*$")
_ORDINAL_RE = re.compile(r"(?:第)?([一二三四五六七八九十\d])个?")
_FOLLOWUP_NORMALIZE_RE = re.compile(r"[\s《》「」『』“”\"'`·.。,:：，、_\-—!?！？]+")
_SHORT_LOCATION_MAX_LEN = 24
MIN_FOLLOWUP_PART_LEN = 2


def resolve_room_query_followup(
    text: str, previous_texts: Sequence[str], *, area_names: Sequence[str] = ()
) -> str:
    """Carry a room metric through adjacent reads, including HA-local turns."""
    normalized = _FOLLOWUP_NORMALIZE_RE.sub("", text)
    names = set(COMMON_AREAS) | set(area_names)
    followups = {
        phrase: area
        for area in names
        for room in (_FOLLOWUP_NORMALIZE_RE.sub("", area),)
        for phrase in (f"那{room}呢", f"{room}呢", f"那么{room}呢")
    }
    area = followups.get(normalized)
    if area is None:
        return text
    for previous in reversed(previous_texts):
        previous_normalized = _FOLLOWUP_NORMALIZE_RE.sub("", previous)
        if previous_normalized in followups:
            continue
        decision = decide_route(previous)
        metrics = state_metrics_from_text(previous)
        if (
            decision.next_action == "call_tool_then_local_render"
            and decision.scope == "indoor_environment"
            and metrics
            and set(metrics) <= {"temperature", "humidity"}
            and not any(word in previous for word in ("空调", "暖气", "温控"))
        ):
            label = "和".join(
                "温度" if metric == "temperature" else "湿度" for metric in metrics
            )
            return f"{area}{label}是多少？"
        break
    return text


_LOCATION_MARKERS = (
    "上海",
    "静安",
    "浦东",
    "黄浦",
    "徐汇",
    "长宁",
    "北京",
    "广州",
    "深圳",
    "杭州",
    "苏州",
    "南京",
    "成都",
    "重庆",
    "武汉",
    "香港",
)
_EN_LOCATION_MARKERS = (
    "shanghai",
    "jingan",
    "jing'an",
    "pudong",
    "beijing",
    "guangzhou",
    "shenzhen",
    "hangzhou",
    "suzhou",
    "nanjing",
    "chengdu",
    "chongqing",
    "wuhan",
    "hong kong",
    "tokyo",
    "london",
    "new york",
    "san francisco",
    "los angeles",
    "singapore",
    "seoul",
    "paris",
    "sydney",
)
_EMBEDDED_EN_LOC_RE = re.compile(
    r"\b(?:in|at|for|from)\s+([A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+)?)\b"
)
_EMBEDDED_ZH_LOC_RE = re.compile(r"(?:在|查|去|看)([\u4e00-\u9fff]{2,6})(?:市|区|县)?")
_EXPLICIT_NEW_CMD_IN_LOC_RE = re.compile(
    r"(打开|关闭|音量|播放|暂停|停止|明天|后天|天气|\bweather\b|\bwho\s+is\b|\btell\s+me\b)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class DialogueFrame:
    """A transactional frame waiting for referents, confirmation, or correction."""

    id: str
    frame_type: str
    operation: str
    status: str
    missing_referents: tuple[str, ...] = ()
    filled_referents: dict[str, Any] = field(default_factory=dict)
    last_prompt: str = ""
    allowed_tools: tuple[str, ...] = ()
    candidates: tuple[dict[str, Any], ...] = ()
    expires_after_turns: int = 2
    turns_seen: int = 0
    route_decision: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return trace-safe frame state."""
        return {
            "id": self.id,
            "frame_type": self.frame_type,
            "operation": self.operation,
            "status": self.status,
            "missing_referents": list(self.missing_referents),
            "filled_referents": dict(self.filled_referents),
            "last_prompt": self.last_prompt,
            "allowed_tools": list(self.allowed_tools),
            "candidates": [dict(candidate) for candidate in self.candidates],
            "expires_after_turns": self.expires_after_turns,
            "turns_seen": self.turns_seen,
            "route_decision": dict(self.route_decision),
        }


@dataclass(frozen=True, slots=True)
class DialogueTransition:
    """One explicit, trace-safe frame state transition."""

    kind: str
    frame_id: str
    from_status: str
    to_status: str
    reason: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "frame_id": self.frame_id,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "reason": self.reason,
        }


@dataclass(slots=True)
class DialogueFrameStack:
    """Short-lived transactional frame stack for follow-up turns."""

    active_frames: list[DialogueFrame] = field(default_factory=list)

    def push(self, frame: DialogueFrame) -> tuple[DialogueTransition, ...]:
        """Push one active frame, replacing stale frames of the same type."""
        transitions: list[DialogueTransition] = []
        retained: list[DialogueFrame] = []
        for item in self.active_frames:
            if (
                item.status in {"awaiting_referent", "awaiting_confirmation"}
                and item.frame_type == frame.frame_type
            ):
                transitions.append(
                    self._set_status(item, "suspended", "replaced_by_new_frame")
                )
            else:
                retained.append(item)
        self.active_frames = retained
        self.active_frames.append(frame)
        transitions.append(
            DialogueTransition("opened", frame.id, "", frame.status, "frame_proposed")
        )
        return tuple(transitions)

    def active_frame(self) -> DialogueFrame | None:
        """Return the newest frame still accepting a follow-up."""
        for frame in reversed(self.active_frames):
            if frame.status in {"awaiting_referent", "awaiting_confirmation"}:
                return frame
        return None

    def complete(self, frame: DialogueFrame) -> DialogueTransition:
        """Mark a frame completed and remove it from active matching."""
        return self._set_status(frame, "completed", "referents_resolved")

    def suspend(self, frame: DialogueFrame) -> DialogueTransition:
        """Suspend a frame when a high-confidence unrelated new task arrives."""
        return self._set_status(frame, "suspended", "unrelated_new_task")

    def expire(self, frame: DialogueFrame) -> DialogueTransition:
        """Expire a stale frame."""
        return self._set_status(frame, "expired", "turn_limit_exceeded")

    def cancel(self, frame: DialogueFrame) -> DialogueTransition:
        """Cancel a frame by user request."""
        return self._set_status(frame, "cancelled", "user_cancelled")

    @staticmethod
    def _set_status(
        frame: DialogueFrame, status: str, reason: str
    ) -> DialogueTransition:
        previous = frame.status
        frame.status = status
        return DialogueTransition(status, frame.id, previous, status, reason)

    def as_dict(self) -> dict[str, Any]:
        """Return trace-safe stack state."""
        return {
            "active_frames": [
                frame.as_dict()
                for frame in self.active_frames
                if frame.status in {"awaiting_referent", "awaiting_confirmation"}
            ],
            "frames": [frame.as_dict() for frame in self.active_frames],
        }


@dataclass(frozen=True, slots=True)
class DialogueTransaction:
    """Resolved relationship between the new utterance and the frame stack."""

    relation: DialogueRelation
    target_frame: DialogueFrame | None = None
    suspended_frame: DialogueFrame | None = None
    slot_updates: dict[str, Any] = field(default_factory=dict)
    effective_text: str = ""
    prompt: str = ""
    interaction_state: InteractionState = "classifying"
    expired: bool = False
    transitions: tuple[DialogueTransition, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return trace-safe transaction state."""
        return {
            "dialogue_relation": self.relation,
            "target_frame_id": self.target_frame.id if self.target_frame else "",
            "suspended_frame_id": (
                self.suspended_frame.id if self.suspended_frame else ""
            ),
            "slot_updates": dict(self.slot_updates),
            "effective_text": self.effective_text,
            "prompt": self.prompt,
            "interaction_state": self.interaction_state,
            "expired": self.expired,
            "transitions": [
                item.as_dict() | {"kind": item.kind} for item in self.transitions
            ],
            "target_frame": self.target_frame.as_dict() if self.target_frame else {},
            "suspended_frame": (
                self.suspended_frame.as_dict() if self.suspended_frame else {}
            ),
        }


def dialogue_frame_from_route(
    turn_id: str,
    route: RouteDecision,
) -> DialogueFrame | None:
    """Create a transactional dialogue frame for routes needing referents."""
    missing = tuple(str(item) for item in route.missing_requirements)
    if "location_hint" not in missing:
        return None
    return DialogueFrame(
        id=f"{turn_id}:weather_location",
        frame_type="weather_forecast",
        operation="forecast",
        status="awaiting_referent",
        missing_referents=("location",),
        allowed_tools=route.allowed_tools,
        last_prompt=route.user_visible_prompt,
        route_decision=route.as_dict(),
    )


def dialogue_frame_from_local_capability(
    turn_id: str,
    prompt: str,
    route: RouteDecision,
    trace_attrs: dict[str, Any],
) -> DialogueFrame | None:
    """Create a transactional frame from a target-resolution proposal."""
    action_trace = trace_attrs.get("action_trace")
    if not isinstance(action_trace, dict):
        return None
    candidate = trace_attrs.get("candidate") or {}
    if candidate.get("action") == "room_set_temperature" and action_trace.get(
        "area_candidates"
    ):
        return DialogueFrame(
            id=f"{turn_id}:target_area",
            frame_type="home_control",
            operation="room_set_temperature",
            status="awaiting_referent",
            missing_referents=("target_area",),
            filled_referents={"target_temperature": candidate["target_temperature"]},
            last_prompt=prompt,
            candidates=tuple(action_trace["area_candidates"]),
            route_decision=route.as_dict(),
        )
    resolution_frame = action_trace.get("resolution_frame")
    if not isinstance(resolution_frame, dict):
        return None
    commitment = resolution_frame.get("commitment")
    referents = resolution_frame.get("referents")
    if (
        resolution_frame.get("frame_type") != "home_control"
        or not isinstance(commitment, dict)
        or commitment.get("state")
        not in {"targeted_clarify", "list_candidates", "ask_missing_slot"}
        or not isinstance(referents, list)
        or not referents
        or not isinstance(referents[0], dict)
        or referents[0].get("slot") != "target_device"
    ):
        return None
    candidates = tuple(
        dict(candidate)
        for candidate in referents[0].get("candidates", ())
        if isinstance(candidate, dict)
    )
    if not candidates:
        return None
    return DialogueFrame(
        id=f"{turn_id}:target_device",
        frame_type="home_control",
        operation=str(resolution_frame.get("operation") or ""),
        status=(
            "awaiting_confirmation"
            if commitment.get("state") == "targeted_clarify"
            else "awaiting_referent"
        ),
        missing_referents=("target_device",),
        filled_referents=(
            {"target_temperature": candidate["target_temperature"]}
            if candidate.get("target_temperature") is not None
            else {}
        ),
        last_prompt=prompt,
        candidates=candidates,
        route_decision={
            **route.as_dict(),
            "resolution_frame": dict(resolution_frame),
            "commitment": dict(commitment),
        },
    )


def resolve_dialogue_transaction(  # noqa: PLR0911 - explicit transaction states aid audit.
    text: str,
    stack: DialogueFrameStack,
) -> DialogueTransaction:
    """Resolve a new utterance against the active frame stack.

    This function classifies the relationship only.  It does not emit user-visible
    UI.  A high-confidence unrelated task suspends the active frame so stale
    prompts do not leak into the new turn.
    """
    value = str(text or "").strip()
    frame = stack.active_frame()
    if frame is None:
        return DialogueTransaction("new_task")

    frame.turns_seen += 1
    if frame.turns_seen > frame.expires_after_turns:
        transition = stack.expire(frame)
        return DialogueTransaction(
            "unresolved", target_frame=frame, expired=True, transitions=(transition,)
        )

    if _CANCEL_RE.match(value):
        transition = stack.cancel(frame)
        return DialogueTransaction(
            "cancellation",
            target_frame=frame,
            prompt="好的，已取消。",
            interaction_state="cancelled",
            transitions=(transition,),
        )

    if "location" in frame.missing_referents and _SEARCH_PERMISSION_RE.match(value):
        return DialogueTransaction(
            "permission",
            target_frame=frame,
            slot_updates={"search_allowed": True},
            prompt=frame.last_prompt or "可以搜索。你想查哪个地方？",
            interaction_state="awaiting_user_info",
        )

    if frame.frame_type == "home_control" and _CONFIRM_RE.match(value):
        if (
            frame.status == "awaiting_confirmation"
            and "target_device" in frame.missing_referents
            and frame.candidates
        ):
            return _commit_device_candidate(stack, frame, frame.candidates[0])
        return DialogueTransaction(
            "confirmation",
            target_frame=frame,
            prompt=frame.last_prompt,
            interaction_state="awaiting_user_info",
        )

    if (
        "location" in frame.missing_referents
        and not _EXPLICIT_NEW_CMD_IN_LOC_RE.search(value)
        and (extracted_loc := _extract_location_value(value))
    ):
        updates = {"location_hint": extracted_loc}
        frame.filled_referents.update(updates)
        transition = stack.complete(frame)
        return DialogueTransaction(
            "slot_fill",
            target_frame=frame,
            slot_updates=updates,
            effective_text=_weather_effective_text_from_route(
                frame.route_decision,
                extracted_loc,
            ),
            interaction_state="slot_filled",
            transitions=(
                DialogueTransition(
                    "filled",
                    frame.id,
                    transition.from_status,
                    transition.from_status,
                    "location_resolved",
                ),
                transition,
            ),
        )

    if _looks_like_new_task(value):
        transition = stack.suspend(frame)
        return DialogueTransaction(
            "new_task",
            suspended_frame=frame,
            prompt="已取消上一操作。",
            interaction_state="suspended",
            transitions=(transition,),
        )

    if "target_area" in frame.missing_referents:
        normalized = _normalize_followup(value)
        matches = [
            candidate
            for candidate in frame.candidates
            if normalized
            in {
                _normalize_followup(label)
                for label in (candidate["name"], *candidate.get("aliases", ()))
            }
        ]
        if len(matches) == 1:
            area = matches[0]
            frame.filled_referents["target_area"] = dict(area)
            transition = stack.complete(frame)
            temperature = frame.filled_referents["target_temperature"]
            return DialogueTransaction(
                "slot_fill",
                target_frame=frame,
                slot_updates={"target_area": dict(area)},
                effective_text=f"把{area['name']}温度调到{temperature:g}度",
                interaction_state="slot_filled",
                transitions=(transition,),
            )

    if "location" in frame.missing_referents and _looks_like_location(value):
        location = value.strip(" 。！？!,.，")
        updates = {"location_hint": location}
        frame.filled_referents.update(updates)
        transition = stack.complete(frame)
        return DialogueTransaction(
            "slot_fill",
            target_frame=frame,
            slot_updates=updates,
            effective_text=_weather_effective_text_from_route(
                frame.route_decision,
                location,
            ),
            interaction_state="slot_filled",
            transitions=(
                DialogueTransition(
                    "filled",
                    frame.id,
                    transition.from_status,
                    transition.from_status,
                    "location_resolved",
                ),
                transition,
            ),
        )

    if (
        frame.frame_type == "home_control"
        and "target_device" in frame.missing_referents
    ):
        candidate = _select_device_candidate(value, frame.candidates)
        if candidate:
            return _commit_device_candidate(stack, frame, candidate)

    return DialogueTransaction(
        "unresolved",
        target_frame=frame,
        prompt=frame.last_prompt,
        interaction_state="awaiting_user_info",
    )


def interaction_state_for_policy_block(
    reason: str,
    metadata: dict[str, Any],
) -> InteractionState:
    """Map policy reasons to user-visible interaction states."""
    blocked_reason = str(metadata.get("blocked_reason") or reason)
    if blocked_reason == "confirmation_required":
        return "confirming_high_risk"
    if blocked_reason in {"missing_user_slot", "missing_requirements"}:
        return "awaiting_user_info"
    if blocked_reason in {"search_forbidden", "tool_disabled", "provider_missing"}:
        return "capability_missing"
    return "blocked"


def _extract_location_value(value: str) -> str:
    """Extract a city/region name from standalone or embedded follow-ups."""
    cleaned = str(value or "").strip(" 。！？!,.，\"'“”`")
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if _LOCATION_ONLY_RE.match(cleaned) and (
        any(marker in cleaned for marker in _LOCATION_MARKERS)
        or any(marker in lowered for marker in _EN_LOCATION_MARKERS)
        or len(cleaned) <= _SHORT_LOCATION_MAX_LEN
    ):
        return cleaned
    for marker in _LOCATION_MARKERS:
        if marker in cleaned:
            return marker
    for marker in _EN_LOCATION_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", lowered):
            return marker.title()
    if m := _EMBEDDED_EN_LOC_RE.search(cleaned):
        return m.group(1).strip()
    if m := _EMBEDDED_ZH_LOC_RE.search(cleaned):
        return m.group(1).strip()
    return ""


def _looks_like_location(value: str) -> bool:
    return bool(_extract_location_value(value))


def _looks_like_new_task(value: str) -> bool:
    """Return true for utterances that should not be bound to an active frame."""
    normalized = value.strip().lower()
    if not normalized:
        return False
    if re.search(
        r"\b("
        r"who\s+(?:is|was)|"
        r"do\s+you\s+know|"
        r"can\s+you|"
        r"tell\s+me|"
        r"what\s+(?:is|are|did)|"
        r"turn\s+(?:on|off)|"
        r"open|close"
        r")\b",
        normalized,
    ):
        return True
    if re.search(
        r"(风速|风向|气温|温度|湿度|能见度|空气质量|降雨量)"
        r".{0,8}(多少|多大|怎样|怎么样|如何|吗|[？?])",
        value,
    ):
        return True
    return bool(
        re.search(
            r"(打开|关闭|查询|查一下|搜索|介绍|告诉我|谁|什么|天气|明天|后天|"
            r"音量|播放|暂停|停止播放|设置|调到)",
            value,
        )
    )


def _select_device_candidate(
    value: str,
    candidates: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    """Resolve a short target-device follow-up against frame candidates."""
    if not candidates:
        return {}
    normalized = _normalize_followup(value)
    if not normalized:
        return {}
    if (index := _candidate_index(value)) and 0 <= index - 1 < len(candidates):
        return candidates[index - 1]
    for candidate in candidates:
        name = str(candidate.get("name") or "")
        entity_id = str(candidate.get("id") or "")
        candidate_text = _normalize_followup(f"{name} {entity_id}")
        if normalized and (
            normalized in candidate_text
            or any(
                part and part in candidate_text for part in _followup_parts(normalized)
            )
        ):
            return candidate
    return {}


def _commit_device_candidate(
    stack: DialogueFrameStack,
    frame: DialogueFrame,
    candidate: dict[str, Any],
) -> DialogueTransaction:
    """Commit one selected target-device candidate into a follow-up turn."""
    name = str(candidate.get("name") or candidate.get("id") or "")
    frame.filled_referents["target_device"] = dict(candidate)
    transition = stack.complete(frame)
    temperature = frame.filled_referents.get("target_temperature")
    effective_text = (
        f"把已确认的{name}温度调到{temperature:g}度"
        if frame.operation == "climate_set_temperature"
        and isinstance(temperature, int | float)
        else _home_control_effective_text(frame.operation, name)
    )
    return DialogueTransaction(
        "slot_fill",
        target_frame=frame,
        slot_updates={"target_device": dict(candidate)},
        effective_text=effective_text,
        interaction_state="slot_filled",
        transitions=(
            DialogueTransition(
                "filled",
                frame.id,
                transition.from_status,
                transition.from_status,
                "target_device_resolved",
            ),
            transition,
        ),
    )


def dialogue_pending_key(
    conversation_id: str | None,
    device_id: str | None,
    entry_id: str,
) -> str:
    """Stable bucket for per-conversation dialogue frames.

    Prefer the conversation; satellites that do not provide one still get
    isolated per device instead of sharing a single entry-wide stack where
    concurrent speech could cross-contaminate pending clarifications.
    """
    return conversation_id or device_id or entry_id


def _candidate_index(value: str) -> int:
    if match := _ORDINAL_RE.search(value):
        token = match.group(1)
        if token.isdigit():
            return int(token)
        return {
            "一": 1,
            "二": 2,
            "两": 2,
            "三": 3,
            "四": 4,
            "五": 5,
            "六": 6,
            "七": 7,
            "八": 8,
            "九": 9,
            "十": 10,
        }.get(token, 0)
    return 0


def _normalize_followup(value: str) -> str:
    normalized = _FOLLOWUP_NORMALIZE_RE.sub("", str(value or "")).lower()
    for word in ("那个", "这个", "的", "一下", "就", "吧"):
        normalized = normalized.replace(word, "")
    return normalized


def _followup_parts(normalized: str) -> tuple[str, ...]:
    return tuple(
        part
        for part in re.split(
            r"(灯|灯泡|球泡|挂灯|宜家|米家|麦希瑟|yeelight)", normalized
        )
        if len(part) >= MIN_FOLLOWUP_PART_LEN
    )


def _home_control_effective_text(operation: str, target_name: str) -> str:
    verb = {
        "turn_on": "打开",
        "turn_off": "关闭",
        "brightness_up": "调亮",
        "brightness_down": "调暗",
        "volume_up": "调高音量",
        "volume_down": "调低音量",
        "volume_set": "调整音量",
        "volume_mute": "静音",
    }.get(operation, "操作")
    return f"{verb}已确认的{target_name}"


def _weather_effective_text_from_route(route: dict[str, Any], location: str) -> str:
    horizon = str(route.get("time_horizon") or "")
    prompt = str(route.get("user_visible_prompt") or "")
    is_en = bool(re.search(r"[A-Za-z]{4,}", prompt))
    if is_en:
        horizon_en = {
            "tomorrow": "tomorrow's",
            "future": "upcoming",
            "today": "today's",
        }.get(horizon, "tomorrow's")
        return f"What's {horizon_en} weather in {location}?"
    horizon_text = {"tomorrow": "明天", "future": "未来", "today": "今天"}.get(
        horizon,
        "",
    )
    return f"{location}{horizon_text}的天气怎么样？"
