"""Local capability execution for deterministic low-risk assistant turns."""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.components.homeassistant import exposed_entities
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Context, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .household_capabilities import (
    async_execute_household_candidate,
    parse_household_candidate,
)
from .resolution import (
    DeviceReference,
    SemanticResolutionFrame,
    resolve_device_referent,
)
from .room_context import resolve_room_areas

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import Event, HomeAssistant, State

    from .capabilities import RouteDecision

LocalActionKind = Literal[
    "turn_on",
    "turn_off",
    "brightness_up",
    "brightness_down",
    "climate_set_temperature",
    "room_set_temperature",
    "room_adjust_temperature",
    "roommind_override_clear",
    "roommind_override_preset",
    "roommind_sleep_action",
    "privacy_forget_last",
    "privacy_clear_history",
    "ui_go_home",
    "household_mode_set",
    "intercom_broadcast",
    "timer_start",
    "timer_cancel",
    "timer_pause",
    "timer_resume",
    "timer_status",
    "todo_add",
    "todo_list",
    "todo_complete",
    "volume_up",
    "volume_down",
    "volume_set",
    "volume_mute",
    "assistant_volume_set",
    "hvac_silent_set",
    "roommind_control_set",
]
LocalActionStatus = Literal[
    "executed",
    "dry_run",
    "partial",
    "clarify",
    "unsupported",
    "not_applicable",
    "error",
]
TargetScope = Literal["single", "area", "all"]

LOW_RISK_DOMAINS = {"climate", "fan", "light", "media_player", "switch"}
CLIMATE_MIN_SETPOINT = 5
CLIMATE_MAX_SETPOINT = 35
ASSISTANT_VOLUME_ENTITIES = (
    "input_number.kukui_tts_volume_day",
    "input_number.kukui_tts_volume_night",
    "input_number.kukui_fallback_clip_volume",
)
BULK_ACTION_MAX_CONCURRENCY = 4

_NORMALIZE_RE = re.compile(r"[\s《》「」『』“”\"'·.。,:：，、_\-—!?！？]+")
_AREA_HINTS = ("客厅", "卧室", "餐厅", "厨房", "书房", "卫生间", "阳台")
_ASSISTANT_VOLUME_RE = re.compile(r"(自己|你说话|你的声音|助手|播报|回答声音|说话声音)")
_MEDIA_VOLUME_RE = re.compile(r"(音箱|播放器|homepod|喇叭|扬声器|电视|媒体|客厅|卧室)")
_HIGH_RISK_RE = re.compile(
    r"(门锁|开门|前门|后门|报警|警报|车库门|卷帘门|门禁|热水器|取暖器|烤箱|炉灶|全屋)"
)
_ACTION_VERBS = (
    r"(?:打开|开启|关闭|关掉|关上|调亮|调暗|设置|调到|调成|调至|设为|"
    r"设定为|改到|改成|静音|开|关)"
)
_ACTION_VERB_RE = re.compile(_ACTION_VERBS)
_NEGATED_ACTION_RE = re.compile(
    rf"(?:(不要|别|不用|无需|禁止).{{0,12}}{_ACTION_VERBS}|"
    rf"{_ACTION_VERBS}.{{0,8}}(不要|别|不用))"
)
_AMBIGUOUS_ACTION_RE = re.compile(
    r"(?=.*(?:打开|开启|开))(?=.*(?:关闭|关掉|关上|关))(?=.*(?:还是|或者|或))"
)


_HVAC_TARGET_RE = re.compile(
    r"(空调|暖通|温控|air\s*conditioner|\bhvac\b|\bac\b)",
    re.IGNORECASE,
)
_HVAC_BEEP_CUE_RE = re.compile(
    r"(提示音|蜂鸣|哔哔|滴滴|滴声|声音|beeps?|chime)",
    re.IGNORECASE,
)
_HVAC_SILENT_CUE_RE = re.compile(
    r"(静音|无声|\bsilent\b|\bunmute\b|\bmute\b)",
    re.IGNORECASE,
)
_HVAC_SILENT_QUESTION_RE = re.compile(
    r"(了吗|了没|开着吗|关着吗|是不是|是否|状态|怎么样|开没开|关没关|\?|？)"
)
_HVAC_UNMUTE_PHRASES = (
    "取消静音",
    "解除静音",
    "关闭静音",
    "退出静音",
    "关掉静音",
    "关了静音",
    "关闭空调静音",
    "关掉空调静音",
    "关了空调静音",
    "取消空调静音",
    "解除空调静音",
    "退出空调静音",
    "关闭暖通静音",
    "取消暖通静音",
    "unmute",
    "disablesilent",
    "turnoffsilent",
    "turnoffacsilent",
    "turnoffhvacsilent",
)
_HVAC_BEEP_ON_VERBS = (
    "打开",
    "开启",
    "恢复",
    "允许",
    "启用",
    "开一下",
    "turnon",
    "enable",
    "restore",
)
_HVAC_BEEP_OFF_VERBS = (
    "关闭",
    "关掉",
    "关上",
    "关了",
    "关一下",
    "禁用",
    "取消",
    "别响",
    "不要响",
    "turnoff",
    "disable",
    "stop",
)

_ROOMMIND_CONTROL_CUE_RE = re.compile(
    r"(roommind|自动温控|智能温控|智能调温|自动调温|自动控温|智能控温|"
    r"全局温控|全屋温控|温控开关|温控控制|智能调节|自动调节|"
    r"smart\s*climate|auto\s*climate|climate\s*control)",
    re.IGNORECASE,
)
_ROOMMIND_VACATION_RE = re.compile(
    r"(度假模式|离家度假|vacation\s*mode)",
    re.IGNORECASE,
)
_ROOMMIND_MODE_CUE_RE = re.compile(
    r"(温控|运行模式|roommind|智能温控|自动温控|smart\s*climate)",
    re.IGNORECASE,
)
_ROOMMIND_MODE_VERB_RE = re.compile(
    r"(设为|调成|切到|切换|改成|设置|set\s*to)",
    re.IGNORECASE,
)
_ROOMMIND_ENABLE_VERBS = (
    "打开",
    "开启",
    "恢复",
    "启用",
    "继续",
    "开一下",
    "进入",
    "turnon",
    "enable",
    "resume",
    "start",
)
_ROOMMIND_DISABLE_VERBS = (
    "关闭",
    "关掉",
    "关上",
    "关了",
    "关一下",
    "暂停",
    "停止",
    "停用",
    "禁用",
    "退出",
    "取消",
    "解除",
    "turnoff",
    "disable",
    "pause",
    "stop",
)
_ROOMMIND_QUESTION_RE = re.compile(
    r"(了吗|了没|开着|关着|是不是|是否|状态|怎么样|开没开|关没关|\?|？)"
)
_ROOMMIND_MODE_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cool_only", ("只制冷", "制冷", "coolonly", "cool")),
    ("heat_only", ("只制热", "制热", "heatonly", "heat")),
    ("dry", ("除湿", "dry")),
    ("fan_only", ("送风", "只送风", "fanonly", "fan")),
    ("auto", ("自动模式", "自动", "auto")),
)


@dataclass(frozen=True, slots=True)
class LocalActionCandidate:
    """A deterministic local action parsed from user text."""

    family: str
    action: LocalActionKind
    domain: str = ""
    area: str = ""
    target_hint: str = ""
    target_scope: TargetScope = "single"
    target_temperature: float | None = None
    volume_level: float | None = None
    mute: bool | None = None
    option: str = ""
    confidence: float = 0.0
    default_area_id: str = ""


@dataclass(frozen=True, slots=True)
class LocalCapabilityResult:
    """Executor result with separated spoken and trace-safe metadata."""

    status: LocalActionStatus
    speech: str
    candidate: LocalActionCandidate | None = None
    service_calls: tuple[dict[str, Any], ...] = ()
    matches: tuple[dict[str, Any], ...] = ()
    reason: str = ""
    panel: dict[str, Any] = field(default_factory=dict)
    action_trace: dict[str, Any] = field(default_factory=dict)

    @property
    def handled(self) -> bool:
        """Return whether the conversation should finalize locally."""
        return self.status != "not_applicable"

    def trace_attrs(self) -> dict[str, Any]:
        """Return structured trace metadata without leaking into speech."""
        candidate = self.candidate
        return {
            "status": self.status,
            "reason": self.reason,
            "llm_used": False,
            "llm_final_used": False,
            "candidate": {
                "family": candidate.family,
                "action": candidate.action,
                "domain": candidate.domain,
                "area": candidate.area,
                "target_hint": candidate.target_hint,
                "target_scope": candidate.target_scope,
                "target_temperature": candidate.target_temperature,
                "volume_level": candidate.volume_level,
                "mute": candidate.mute,
                "option": candidate.option,
                "confidence": candidate.confidence,
            }
            if candidate
            else None,
            "service_calls": deepcopy(list(self.service_calls)),
            "matches": deepcopy(list(self.matches)),
            "panel": deepcopy(self.panel),
            "action_trace": deepcopy(self.action_trace),
        }


def hvac_silent_candidate(text: str) -> LocalActionCandidate | None:
    """Parse HVAC/AC beep-mute and silent-policy voice commands deterministically."""
    raw = str(text or "").strip()
    if not raw or not _HVAC_TARGET_RE.search(raw):
        return None
    has_beep_cue = bool(_HVAC_BEEP_CUE_RE.search(raw))
    has_silent_cue = bool(_HVAC_SILENT_CUE_RE.search(raw))
    if not has_beep_cue and not has_silent_cue:
        return None
    if _HVAC_SILENT_QUESTION_RE.search(raw):
        return None
    normalized = _normalize(raw)
    if unsafe_action_intent_reason(normalized):
        return None

    option = ""
    mute: bool | None = None
    if "自动化静音" in normalized or "silentautomations" in normalized:
        option = "silent_automations"
        mute = True
    elif any(phrase in normalized for phrase in _HVAC_UNMUTE_PHRASES) or (
        has_beep_cue
        and not has_silent_cue
        and any(v in normalized for v in _HVAC_BEEP_ON_VERBS)
    ):
        mute = False
    elif has_silent_cue or (
        has_beep_cue and any(v in normalized for v in _HVAC_BEEP_OFF_VERBS)
    ):
        mute = True
    if mute is None:
        return None

    area = _area_from_text(raw)
    return LocalActionCandidate(
        family="home_control",
        action="hvac_silent_set",
        domain="select" if (area or option) else "switch",
        area=area,
        target_hint=raw,
        mute=mute,
        option=option,
        confidence=0.92,
    )


def _roommind_mode_from_text(raw: str, normalized: str) -> str:
    if not (_ROOMMIND_MODE_CUE_RE.search(raw) and _ROOMMIND_MODE_VERB_RE.search(raw)):
        return ""
    if any(w in normalized for w in ("静音", "提示音", "蜂鸣", "silent", "beep")):
        return ""
    for mode_val, keywords in _ROOMMIND_MODE_MAP:
        if any(kw in normalized for kw in keywords):
            return mode_val
    return ""


_GLOBAL_SCOPE_RE = re.compile(
    r"(全屋|全局|所有房间|全部房间|整个家|家里所有)", re.IGNORECASE
)
_ROOM_OVERRIDE_CLEAR_RE = re.compile(
    r"(取消手动覆盖|取消温度覆盖|取消覆盖|清除覆盖|恢复自动日程|恢复温控日程|恢复日程|恢复默认温度)",
    re.IGNORECASE,
)
_ROOM_SLEEP_PREWARM_RE = re.compile(r"(预热电热毯|暖被窝|预热被窝)")
_ROOM_SLEEP_NOW_RE = re.compile(r"(准备睡觉|我要睡觉|该睡觉|去睡觉|进入睡眠模式)")
_ROOM_SLEEP_SKIP_RE = re.compile(
    r"(今晚别开电热毯|今晚跳过电热毯|跳过电热毯|关闭电热毯|关掉电热毯)"
)
_ROOM_SLEEP_CLEAR_RE = re.compile(r"(恢复睡眠计划|取消今晚睡眠|取消睡眠覆盖)")
_ROOM_PRESET_ECO_RE = re.compile(r"(温控节能模式|开启节能温控|开启省电温控|房间节能模式)")
_ROOM_PRESET_BOOST_RE = re.compile(r"(快速制热|快速制冷|温控速热|温控速冷|强力温控)")
_ADJUST_UP_DELTA_RE = re.compile(
    r"(?:调高|升高|提高|调暖|加|升|升温)\s*([0-9]+(?:\.[0-9]+)?|半|一|两|二|三)?\s*(?:度|℃|°)"
)
_ADJUST_DOWN_DELTA_RE = re.compile(
    r"(?:调低|降低|调凉|调冷|减|降|降温)\s*([0-9]+(?:\.[0-9]+)?|半|一|两|二|三)?\s*(?:度|℃|°)"
)
_SUBJECTIVE_WARM_RE = re.compile(r"(我有点冷|有点冷|好冷|太冷了|偏冷|冷了点)")
_SUBJECTIVE_COOL_RE = re.compile(r"(我有点热|有点热|好热|太热了|太闷|热了点)")
_CHINESE_DELTA_WORDS = {"半": 0.5, "一": 1.0, "两": 2.0, "二": 2.0, "三": 3.0}
_DEFAULT_VOICE_OVERRIDE_HOURS = 4.0
_DEFAULT_ADJUST_OVERRIDE_HOURS = 3.0


def _parse_delta_value(token: str | None, default: float = 1.0) -> float:
    if not token:
        return default
    if token in _CHINESE_DELTA_WORDS:
        return _CHINESE_DELTA_WORDS[token]
    try:
        val = float(token)
        return val if 0.5 <= val <= 10.0 else default
    except ValueError:
        return default


def _parse_override_duration_hours(text: str) -> tuple[float | None, bool]:
    """Extract explicit hold duration in hours; return (hours, is_explicit)."""
    raw = str(text or "")
    if "半小时" in raw or "半个小时" in raw:
        return 0.5, True
    if m := re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:个小时|小时|hrs?|hours?|h\b)", raw, re.I):
        return max(0.0, min(168.0, float(m.group(1)))), True
    if "两小时" in raw or "两个小时" in raw:
        return 2.0, True
    if "一小时" in raw or "一个小时" in raw:
        return 1.0, True
    if m := re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:分钟|mins?|minutes?|m\b)", raw, re.I):
        return max(0.1, min(168.0, round(float(m.group(1)) / 60.0, 2))), True
    if "今晚" in raw or "整晚" in raw:
        return 8.0, True
    if any(w in raw for w in ("永久", "一直", "长期")):
        return 0.0, True
    return None, False


def _roommind_sleep_or_override_candidate(text: str, normalized: str) -> LocalActionCandidate | None:
    """Parse timed/relative/preset/clear RoomMind policy and sleep voice intents."""
    raw = str(text or "").strip()
    area = _area_from_text(raw)

    if _ROOM_SLEEP_PREWARM_RE.search(normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_sleep_action",
            area=area,
            target_hint=raw,
            option="pre_warm",
            confidence=0.92,
        )
    if _ROOM_SLEEP_SKIP_RE.search(normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_sleep_action",
            area=area,
            target_hint=raw,
            option="skip_tonight",
            confidence=0.92,
        )
    if _ROOM_SLEEP_CLEAR_RE.search(normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_sleep_action",
            area=area,
            target_hint=raw,
            option="clear",
            confidence=0.9,
        )
    if _ROOM_SLEEP_NOW_RE.search(normalized) and not any(w in normalized for w in ("别", "不要", "取消")):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_sleep_action",
            area=area,
            target_hint=raw,
            option="sleep_now",
            confidence=0.9,
        )
    if _ROOM_OVERRIDE_CLEAR_RE.search(normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_override_clear",
            domain="climate",
            area=area,
            target_hint=raw,
            confidence=0.92,
        )
    if _ROOM_PRESET_ECO_RE.search(normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_override_preset",
            domain="climate",
            area=area,
            target_hint=raw,
            option="eco",
            confidence=0.9,
        )
    if _ROOM_PRESET_BOOST_RE.search(normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_override_preset",
            domain="climate",
            area=area,
            target_hint=raw,
            option="boost",
            confidence=0.9,
        )

    if not any(w in normalized for w in ("音量", "声音", "亮度", "音箱", "电视", "灯光")):
        delta: float | None = None
        if m := _ADJUST_UP_DELTA_RE.search(raw):
            delta = _parse_delta_value(m.group(1), 1.0)
        elif m := _ADJUST_DOWN_DELTA_RE.search(raw):
            delta = -_parse_delta_value(m.group(1), 1.0)
        elif any(w in normalized for w in ("调高一度", "调暖一点", "暖和一点", "温度高一点", "温度调高")):
            delta = 1.0
        elif any(w in normalized for w in ("调低一度", "调凉一点", "凉快一点", "温度低一点", "温度调低")):
            delta = -1.0
        elif _SUBJECTIVE_WARM_RE.search(normalized):
            delta = 1.0
        elif _SUBJECTIVE_COOL_RE.search(normalized):
            delta = -1.0
        if delta is not None:
            return LocalActionCandidate(
                family="home_control",
                action="room_adjust_temperature",
                domain="climate",
                area=area,
                target_hint=raw,
                target_temperature=delta,
                confidence=0.9,
            )
    return None


def roommind_control_candidate(text: str) -> LocalActionCandidate | None:
    """Parse global/room RoomMind control, vacation, mode, sleep, and adjustment commands."""
    raw = str(text or "").strip()
    normalized = _normalize(raw)
    if (
        not raw
        or not normalized
        or _ROOMMIND_QUESTION_RE.search(raw)
        or hvac_silent_candidate(raw) is not None
        or (not _ROOM_SLEEP_SKIP_RE.search(normalized) and unsafe_action_intent_reason(normalized))
    ):
        return None

    if (ext := _roommind_sleep_or_override_candidate(raw, normalized)) is not None:
        return ext

    has_enable = any(v in normalized for v in _ROOMMIND_ENABLE_VERBS)
    has_disable = any(v in normalized for v in _ROOMMIND_DISABLE_VERBS)
    area = _area_from_text(raw)

    if _ROOMMIND_VACATION_RE.search(raw) and (has_enable or has_disable):
        enabled = has_enable and not has_disable
        return LocalActionCandidate(
            family="home_control",
            action="roommind_control_set",
            domain="switch",
            target_hint=raw,
            mute=not enabled,
            option="vacation_on" if enabled else "vacation_off",
            confidence=0.92,
        )

    if mode_val := _roommind_mode_from_text(raw, normalized):
        return LocalActionCandidate(
            family="home_control",
            action="roommind_control_set",
            domain="select",
            area=area,
            target_hint=raw,
            option=f"mode:{mode_val}",
            confidence=0.9,
        )

    has_cue = bool(_ROOMMIND_CONTROL_CUE_RE.search(raw)) or ("温控" in normalized)
    if (
        not has_cue
        or not (has_enable or has_disable)
        or _climate_target_temperature(re.sub(r"\s+", "", raw)) is not None
    ):
        return None
    enabled = has_enable and not has_disable
    return LocalActionCandidate(
        family="home_control",
        action="roommind_control_set",
        domain="switch",
        area=area,
        target_hint=raw,
        mute=not enabled,
        option="climate_control_on" if enabled else "climate_control_off",
        confidence=0.92,
    )


def household_capability_candidate(text: str) -> LocalActionCandidate | None:
    """Return a local household fast-path candidate (todo, timer, intercom, mode, privacy)."""
    normalized = _normalize(text)
    if not normalized or unsafe_action_intent_reason(normalized):
        return None
    return parse_household_candidate(text, normalized, LocalActionCandidate)


def local_action_candidate(text: str) -> LocalActionCandidate | None:
    """Return a local low-risk action candidate, if the text is deterministic."""
    normalized = _normalize(text)
    if not normalized or unsafe_action_intent_reason(normalized):
        return None
    if (hh := household_capability_candidate(text)) is not None:
        return hh
    if (silent := hvac_silent_candidate(text)) is not None:
        return silent
    if (roommind := roommind_control_candidate(text)) is not None:
        return roommind
    if _HIGH_RISK_RE.search(normalized):
        return None
    if "音量" in normalized or "声音" in normalized or "静音" in normalized:
        return _volume_candidate(text, normalized)
    return _home_control_candidate(text, normalized)


def unsafe_action_intent_reason(text: str) -> str:
    """Return why an apparent action must not be committed locally."""
    normalized = _normalize(text)
    if not normalized or not _ACTION_VERB_RE.search(normalized):
        return ""
    if _ROOM_SLEEP_SKIP_RE.search(normalized):
        return ""
    if _NEGATED_ACTION_RE.search(normalized):
        return "negated_action"
    if _AMBIGUOUS_ACTION_RE.search(normalized):
        return "ambiguous_action"
    return ""


_HOUSEHOLD_ACTIONS = frozenset(
    {
        "privacy_forget_last",
        "privacy_clear_history",
        "ui_go_home",
        "household_mode_set",
        "intercom_broadcast",
        "timer_start",
        "timer_cancel",
        "timer_pause",
        "timer_resume",
        "timer_status",
        "todo_add",
        "todo_list",
        "todo_complete",
    }
)


async def async_try_execute_local_capability(
    hass: HomeAssistant,
    text: str,
    route_decision: RouteDecision,
    *,
    default_area_id: str = "",
) -> LocalCapabilityResult | None:
    """Execute a local capability when the route explicitly selected one."""
    if route_decision.task_family not in {
        "home_control",
        "volume_control",
        "list_management",
        "timer_control",
        "intercom",
        "household_mode",
    }:
        return None
    candidate = local_action_candidate(text)
    if candidate is None:
        return None
    if default_area_id and not candidate.default_area_id:
        candidate = replace(candidate, default_area_id=default_area_id)
    if candidate.action in _HOUSEHOLD_ACTIONS:
        return await async_execute_household_candidate(hass, candidate, LocalCapabilityResult)
    specialized = {
        "assistant_volume_set": _async_execute_assistant_volume,
        "room_set_temperature": _async_execute_room_temperature,
        "room_adjust_temperature": _async_execute_room_adjust_temperature,
        "roommind_override_clear": _async_execute_roommind_override_clear,
        "roommind_override_preset": _async_execute_roommind_override_preset,
        "roommind_sleep_action": _async_execute_roommind_sleep_action,
        "hvac_silent_set": _async_execute_hvac_silent,
        "roommind_control_set": _async_execute_roommind_control,
    }
    handler = specialized.get(candidate.action, _async_execute_ha_action)
    return await handler(hass, candidate)


def _home_control_candidate(text: str, normalized: str) -> LocalActionCandidate | None:
    domain = _domain_from_text(normalized)
    if re.search(r"(了吗|了没|是否|是不是)", text):
        return None
    target_temperature = _climate_target_temperature(re.sub(r"\s+", "", text))
    if (
        not domain
        and target_temperature is not None
        and any(word in normalized for word in ("温度", "室温", "舒适目标"))
    ):
        return LocalActionCandidate(
            family="home_control",
            action="room_set_temperature",
            domain="climate",
            target_hint=text,
            target_temperature=target_temperature,
            confidence=0.9,
        )
    if domain not in LOW_RISK_DOMAINS:
        return None
    if domain == "climate" and target_temperature is not None:
        return LocalActionCandidate(
            family="home_control",
            action="climate_set_temperature",
            domain=domain,
            area=_area_from_text(text),
            target_hint=_climate_target_hint(text, normalized),
            target_scope=_target_scope(text, domain=domain),
            target_temperature=target_temperature,
            confidence=0.88,
        )
    action: LocalActionKind | None = None
    if any(word in normalized for word in ("调亮", "亮一点", "更亮")):
        action = "brightness_up"
        domain = "light"
    elif any(word in normalized for word in ("调暗", "暗一点", "更暗")):
        action = "brightness_down"
        domain = "light"
    elif any(word in normalized for word in ("关闭", "关掉", "关上", "关一下", "关了")):
        action = "turn_off"
    elif any(word in normalized for word in ("打开", "开启", "开一下", "开了")):
        action = "turn_on"
    if action is None:
        return None
    return LocalActionCandidate(
        family="home_control",
        action=action,
        domain=domain,
        area=_area_from_text(text),
        target_hint=_target_hint(text),
        target_scope=_target_scope(text, domain=domain),
        confidence=0.86,
    )


def _volume_candidate(text: str, normalized: str) -> LocalActionCandidate | None:
    is_assistant = bool(_ASSISTANT_VOLUME_RE.search(normalized))
    is_media = bool(_MEDIA_VOLUME_RE.search(normalized))
    if is_assistant and not is_media:
        level = _volume_level_from_text(normalized)
        if level is None:
            level = (
                1.0
                if "大" in normalized or "高" in normalized or "最大" in normalized
                else 0.5
            )
        return LocalActionCandidate(
            family="volume_control",
            action="assistant_volume_set",
            area=_area_from_text(text),
            target_hint="assistant",
            volume_level=level,
            confidence=0.82,
        )
    if not is_media:
        return None
    action: LocalActionKind = "volume_set"
    level = _volume_level_from_text(normalized)
    mute: bool | None = None
    if "静音" in normalized:
        action = "volume_mute"
        mute = not any(word in normalized for word in ("取消静音", "解除静音"))
    elif level is not None:
        action = "volume_set"
    elif any(word in normalized for word in ("调高", "调大", "大一点", "高一点")):
        action = "volume_up"
    elif any(word in normalized for word in ("调低", "调小", "小一点", "低一点")):
        action = "volume_down"
    else:
        return None
    return LocalActionCandidate(
        family="volume_control",
        action=action,
        domain="media_player",
        area=_area_from_text(text),
        target_hint=_target_hint(text),
        volume_level=level,
        mute=mute,
        confidence=0.84,
    )


def _climate_target_temperature(normalized: str) -> float | None:
    match = re.search(
        r"(?:温度)?(?:调到|调成|调至|设为|设置为|设置到|设定为|改到|改成)([+-]?\d+(?:\.\d+)?)度?",
        normalized,
    )
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    if not CLIMATE_MIN_SETPOINT <= value <= CLIMATE_MAX_SETPOINT:
        return None
    return value


def _climate_target_hint(text: str, normalized: str) -> str:
    hint = re.sub(
        r"(?:的)?(?:温度)?(?:调到|调成|调至|设为|设置为|设置到|设定为|改到|改成)[+-]?\d+(?:\.\d+)?度?",
        "",
        normalized,
    )
    for word in ("把", "将", "请", "帮我", "帮忙"):
        hint = hint.replace(word, "")
    return hint or _target_hint(text) or "空调"


def _resolve_room_areas_with_default(
    hass: HomeAssistant,
    text: str,
    default_area_id: str,
    *,
    allow_global_cue: bool = True,
) -> tuple[list[ar.AreaEntry], bool]:
    """Resolve room areas from text, falling back to satellite default_area_id."""
    areas, ambiguous = resolve_room_areas(hass, text)
    if areas or ambiguous:
        return areas, ambiguous
    if allow_global_cue and _GLOBAL_SCOPE_RE.search(str(text or "")):
        return [], False
    if default_area_id:
        try:
            area = ar.async_get(hass).async_get_area(default_area_id)
            if area is not None:
                return [area], False
        except Exception:  # noqa: BLE001
            pass
    return [], False


def _default_area_name(hass: HomeAssistant, default_area_id: str) -> str:
    if not default_area_id:
        return ""
    try:
        area = ar.async_get(hass).async_get_area(default_area_id)
        return area.name if area is not None and area.name else ""
    except Exception:  # noqa: BLE001
        return ""


def _roommind_active_for_area(hass: HomeAssistant, area_id: str) -> bool:
    """Return True when both global and room RoomMind control switches are on."""
    ent_reg = er.async_get(hass)
    global_eid = (
        ent_reg.async_get_entity_id("switch", "roommind", "roommind_climate_control")
        if ent_reg is not None
        else None
    ) or "switch.roommind_climate_control"
    global_st = hass.states.get(global_eid)
    if global_st is not None and global_st.state != "on":
        return False
    room_eid = (
        ent_reg.async_get_entity_id("switch", "roommind", f"roommind_{area_id}_climate_control")
        if ent_reg is not None
        else None
    ) or f"switch.roommind_{area_id}_climate_control"
    room_st = hass.states.get(room_eid)
    return room_st is not None and room_st.state == "on"


def _roommind_explicitly_paused(hass: HomeAssistant, area_id: str) -> bool:
    """Return True only when an existing RoomMind control switch is explicitly off."""
    ent_reg = er.async_get(hass)
    global_eid = (
        ent_reg.async_get_entity_id("switch", "roommind", "roommind_climate_control")
        if ent_reg is not None
        else None
    ) or "switch.roommind_climate_control"
    global_st = hass.states.get(global_eid)
    if global_st is not None and global_st.state == "off":
        return True
    room_eid = (
        ent_reg.async_get_entity_id("switch", "roommind", f"roommind_{area_id}_climate_control")
        if ent_reg is not None
        else None
    ) or f"switch.roommind_{area_id}_climate_control"
    room_st = hass.states.get(room_eid)
    return room_st is not None and room_st.state == "off"


def _entity_single_area_id(hass: HomeAssistant, entity_id: str) -> str:
    try:
        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
        entry = ent_reg.async_get(entity_id)
        if entry is None:
            return ""
        if entry.area_id:
            return entry.area_id
        if entry.device_id:
            device = dev_reg.async_get(entry.device_id)
            if device and device.area_id:
                return device.area_id
    except Exception:  # noqa: BLE001
        pass
    return ""


def _entity_matches_roommind_comfort(entity_id: str) -> bool:
    return entity_id.startswith("climate.roommind_") and entity_id.endswith("_comfort")


async def _async_execute_ha_action(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    if _targets_all_entities(candidate):
        return await _async_execute_all_targets(hass, candidate)

    if not candidate.area and candidate.default_area_id:
        default_area = _default_area_name(hass, candidate.default_area_id)
        if default_area:
            candidate = replace(candidate, area=default_area)

    resolution_frame = _resolve_device_frame(hass, candidate)
    commitment = resolution_frame.commitment
    if commitment.state != "execute":
        matches = _states_for_candidate_ids(
            hass, _candidate_entity_ids(resolution_frame)
        )
        return LocalCapabilityResult(
            "clarify",
            commitment.prompt or _missing_target_speech(candidate),
            candidate=candidate,
            matches=tuple(_match_trace(match) for match in matches),
            reason=commitment.reason,
            action_trace=_resolution_action_trace(resolution_frame),
        )

    matches = _states_for_candidate_ids(hass, _committed_entity_ids(resolution_frame))
    if not matches:
        return LocalCapabilityResult(
            "clarify",
            _missing_target_speech(candidate),
            candidate=candidate,
            reason="no_matching_entity",
            action_trace=_resolution_action_trace(resolution_frame),
        )
    if _needs_single_target(candidate) and len(matches) > 1:
        return LocalCapabilityResult(
            "clarify",
            _ambiguous_target_speech(candidate, matches),
            candidate=candidate,
            matches=tuple(_match_trace(match) for match in matches),
            reason="ambiguous_target",
            action_trace=_resolution_action_trace(resolution_frame),
        )

    # Policy-first RoomMind coordination when voice targets an AC inside an active RoomMind room.
    raw_lower = str(candidate.target_hint or "").lower()
    explicit_raw_ac = any(w in raw_lower for w in ("物理空调", "直接控制空调", "单独控制空调"))
    if (
        len(matches) == 1
        and candidate.domain == "climate"
        and not explicit_raw_ac
        and not _entity_matches_roommind_comfort(matches[0].entity_id)
    ):
        target_area_id = _entity_single_area_id(hass, matches[0].entity_id) or candidate.default_area_id
        if target_area_id and _roommind_active_for_area(hass, target_area_id):
            if candidate.action == "climate_set_temperature":
                return await _async_execute_room_temperature(
                    hass,
                    replace(
                        candidate,
                        action="room_set_temperature",
                        default_area_id=target_area_id,
                    ),
                )
            if candidate.action == "turn_off":
                ent_reg = er.async_get(hass)
                ctrl_eid = (
                    ent_reg.async_get_entity_id("switch", "roommind", f"roommind_{target_area_id}_climate_control")
                    if ent_reg is not None
                    else None
                ) or f"switch.roommind_{target_area_id}_climate_control"
                pause_call = await _async_dispatch_service(
                    hass, "switch", "turn_off", {ATTR_ENTITY_ID: [ctrl_eid]}
                )
                ac_res = await _async_dispatch_action(
                    hass, candidate, matches, _resolution_action_trace(resolution_frame)
                )
                if ac_res.status == "executed":
                    area_entry = ar.async_get(hass).async_get_area(target_area_id)
                    area_label = area_entry.name if area_entry else candidate.area or "该房间"
                    return LocalCapabilityResult(
                        "executed",
                        f"已暂停{area_label}自动温控，{ac_res.speech}",
                        candidate=candidate,
                        service_calls=(pause_call, *ac_res.service_calls),
                        matches=ac_res.matches,
                        action_trace={
                            **ac_res.action_trace,
                            "control_scope": "roommind_pause_and_ac_off",
                            "paused_room": target_area_id,
                        },
                    )
                return ac_res

    return await _async_dispatch_action(
        hass, candidate, matches, _resolution_action_trace(resolution_frame)
    )


async def _async_apply_room_temperature_target(
    hass: HomeAssistant,
    candidate: LocalActionCandidate,
    area: ar.AreaEntry,
    target_temp: float,
    *,
    default_duration_hours: float,
) -> LocalCapabilityResult:
    """Apply a room comfort target via roommind.set_override (or climate fallback)."""
    ent_reg = er.async_get(hass)
    entity_id = (
        ent_reg.async_get_entity_id("climate", "roommind", f"roommind_{area.id}_comfort")
        if ent_reg is not None
        else None
    ) or f"climate.roommind_{area.id}_comfort"
    state = hass.states.get(entity_id)
    if state is not None and state.state == "unavailable" and _roommind_explicitly_paused(hass, area.id):
        return LocalCapabilityResult(
            "error",
            f"{area.name}的自动温控当前已暂停，你可以先说“打开{area.name}自动温控”，或直接控制空调。",
            candidate=candidate,
            reason="roommind_paused",
            action_trace={"control_scope": "room_comfort", "area_id": area.id, "paused": True},
        )
    if (
        state is None
        or _entity_exclusion_reason(hass, state)
        or not exposed_entities.async_should_expose(hass, "conversation", entity_id)
    ):
        return LocalCapabilityResult(
            "error",
            f"{area.name}的舒适温度控制当前不可用。",
            candidate=candidate,
            reason="room_comfort_unavailable",
        )

    dur_h, is_explicit = _parse_override_duration_hours(candidate.target_hint)
    effective_dur = dur_h if is_explicit else default_duration_hours
    has_set_override = (
        getattr(hass, "services", None) is not None
        and callable(getattr(hass.services, "has_service", None))
        and hass.services.has_service("roommind", "set_override")
    )
    if has_set_override:
        svc_data: dict[str, Any] = {
            "area_id": area.id,
            "override_type": "custom",
            "temperature": target_temp,
        }
        if effective_dur and effective_dur > 0:
            svc_data["duration_hours"] = effective_dur
        dispatch = await _async_dispatch_service(hass, "roommind", "set_override", svc_data)
        dispatch["control_scope"] = "room_comfort"
        if dispatch["dispatch_status"] == "failed":
            return LocalCapabilityResult(
                "error",
                "执行失败了，请稍后再试。",
                candidate=candidate,
                service_calls=(dispatch,),
                matches=(_match_trace(state),),
                reason=dispatch["error"],
            )
        new_state = hass.states.get(entity_id)
        attrs = new_state.attributes if new_state else {}
        suppressed = bool(attrs.get("override_suppressed"))
        temp_str = _format_temperature(target_temp)
        dur_suffix = (
            f"，持续{_format_temperature(effective_dur)}小时"
            if effective_dur and effective_dur > 0
            else "（长期保持）"
        )
        away_suffix = "当前离家策略仍优先。" if suppressed else ""
        return LocalCapabilityResult(
            "executed",
            f"已将{area.name}舒适目标设为{temp_str}度{dur_suffix}。{away_suffix}",
            candidate=candidate,
            service_calls=(dispatch,),
            matches=(_match_trace(state),),
            action_trace={
                "control_scope": "room_comfort",
                "area_id": area.id,
                "duration_hours": effective_dur,
            },
        )

    return await _async_dispatch_action(
        hass,
        replace(candidate, action="room_set_temperature", target_temperature=target_temp),
        [state],
        {"control_scope": "room_comfort", "area_id": area.id},
    )


async def _async_execute_room_temperature(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Change the existing room policy; the RoomMind Control Cycle owns actuation."""
    areas, ambiguous = _resolve_room_areas_with_default(
        hass, candidate.target_hint, candidate.default_area_id, allow_global_cue=False
    )
    if ambiguous or len(areas) != 1:
        return LocalCapabilityResult(
            "clarify",
            "你想调整哪个房间的舒适温度？",
            candidate=candidate,
            reason="ambiguous_target" if areas else "room_missing",
            action_trace={
                "control_scope": "room_comfort",
                "area_candidates": [
                    {"id": area.id, "name": area.name, "aliases": sorted(area.aliases)}
                    for area in areas or ar.async_get(hass).async_list_areas()
                ],
            },
        )
    assert candidate.target_temperature is not None
    return await _async_apply_room_temperature_target(
        hass,
        candidate,
        areas[0],
        float(candidate.target_temperature),
        default_duration_hours=_DEFAULT_VOICE_OVERRIDE_HOURS,
    )


async def _async_execute_room_adjust_temperature(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Adjust room comfort setpoint up or down relative to current target/reading."""
    areas, ambiguous = _resolve_room_areas_with_default(
        hass, candidate.target_hint, candidate.default_area_id, allow_global_cue=False
    )
    if ambiguous or len(areas) != 1:
        return LocalCapabilityResult(
            "clarify",
            "你想调整哪个房间的温度？",
            candidate=candidate,
            reason="ambiguous_target" if areas else "room_missing",
        )
    area = areas[0]
    ent_reg = er.async_get(hass)
    entity_id = (
        ent_reg.async_get_entity_id("climate", "roommind", f"roommind_{area.id}_comfort")
        if ent_reg is not None
        else None
    ) or f"climate.roommind_{area.id}_comfort"
    state = hass.states.get(entity_id)
    base = 23.0
    if state is not None:
        attrs = state.attributes
        for k in ("temperature", "current_temperature"):
            val = attrs.get(k)
            if isinstance(val, int | float) and not isinstance(val, bool):
                base = float(val)
                break
    delta = float(candidate.target_temperature or 0.0)
    new_target = max(16.0, min(30.0, round((base + delta) * 2.0) / 2.0))
    return await _async_apply_room_temperature_target(
        hass,
        candidate,
        area,
        new_target,
        default_duration_hours=_DEFAULT_ADJUST_OVERRIDE_HOURS,
    )


async def _async_execute_roommind_override_clear(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Clear active override and return room to its automatic RoomMind schedule."""
    areas, ambiguous = _resolve_room_areas_with_default(
        hass, candidate.target_hint, candidate.default_area_id, allow_global_cue=False
    )
    if ambiguous or len(areas) != 1:
        return LocalCapabilityResult(
            "clarify",
            "你想恢复哪个房间的自动温控日程？",
            candidate=candidate,
            reason="ambiguous_area" if areas else "room_missing",
        )
    area = areas[0]
    if hass.services.has_service("roommind", "clear_override"):
        dispatch = await _async_dispatch_service(
            hass, "roommind", "clear_override", {"area_id": area.id}
        )
    else:
        ent_reg = er.async_get(hass)
        entity_id = (
            ent_reg.async_get_entity_id("climate", "roommind", f"roommind_{area.id}_comfort")
            if ent_reg is not None
            else None
        ) or f"climate.roommind_{area.id}_comfort"
        dispatch = await _async_dispatch_service(
            hass, "climate", "set_preset_mode", {ATTR_ENTITY_ID: [entity_id], "preset_mode": "schedule"}
        )
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "取消覆盖失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            reason=dispatch["error"],
        )
    return LocalCapabilityResult(
        "executed",
        f"已取消{area.name}的手动温度覆盖，恢复自动温控日程。",
        candidate=candidate,
        service_calls=(dispatch,),
        action_trace={"control_scope": "roommind_clear_override", "area_id": area.id},
    )


async def _async_execute_roommind_override_preset(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Apply RoomMind eco or boost preset override."""
    areas, ambiguous = _resolve_room_areas_with_default(
        hass, candidate.target_hint, candidate.default_area_id, allow_global_cue=False
    )
    if ambiguous or len(areas) != 1:
        return LocalCapabilityResult(
            "clarify",
            "你想切换哪个房间的温控预设？",
            candidate=candidate,
            reason="ambiguous_area" if areas else "room_missing",
        )
    area = areas[0]
    preset = candidate.option if candidate.option in ("eco", "boost") else "eco"
    dur_h, is_explicit = _parse_override_duration_hours(candidate.target_hint)
    effective_dur = dur_h if is_explicit else _DEFAULT_VOICE_OVERRIDE_HOURS
    svc_data: dict[str, Any] = {"area_id": area.id, "override_type": preset}
    if effective_dur and effective_dur > 0:
        svc_data["duration_hours"] = effective_dur
    dispatch = await _async_dispatch_service(hass, "roommind", "set_override", svc_data)
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "设置温控预设失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            reason=dispatch["error"],
        )
    label = "节能温控" if preset == "eco" else "舒适速调"
    return LocalCapabilityResult(
        "executed",
        f"已将{area.name}切换为{label}模式。",
        candidate=candidate,
        service_calls=(dispatch,),
        action_trace={"control_scope": "roommind_preset_override", "area_id": area.id, "preset": preset},
    )


async def _async_execute_roommind_sleep_action(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Execute RoomMind sleep phase / heated-blanket voice actions."""
    areas, ambiguous = _resolve_room_areas_with_default(
        hass, candidate.target_hint, candidate.default_area_id, allow_global_cue=False
    )
    if ambiguous or len(areas) != 1:
        return LocalCapabilityResult(
            "clarify",
            "你想操作哪个房间的睡眠或电热毯设置？",
            candidate=candidate,
            reason="ambiguous_area" if areas else "room_missing",
        )
    area = areas[0]
    action = candidate.option or "pre_warm"
    if not hass.services.has_service("roommind", "sleep_action"):
        return LocalCapabilityResult(
            "error",
            "房间睡眠联动服务尚未启用。",
            candidate=candidate,
            reason="sleep_action_service_missing",
        )
    dispatch = await _async_dispatch_service(
        hass, "roommind", "sleep_action", {"area_id": area.id, "action": action}
    )
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "执行睡眠设置失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            reason=dispatch["error"],
        )
    speech_map = {
        "pre_warm": f"已为{area.name}开启被窝预热。",
        "sleep_now": f"好的，已将{area.name}切换到睡眠温控模式，祝你晚安。",
        "skip_tonight": f"好的，今晚将跳过{area.name}的电热毯加热。",
        "clear": f"已恢复{area.name}的默认睡眠温控计划。",
    }
    return LocalCapabilityResult(
        "executed",
        speech_map.get(action, f"已更新{area.name}睡眠设置。"),
        candidate=candidate,
        service_calls=(dispatch,),
        action_trace={"control_scope": "roommind_sleep_action", "area_id": area.id, "sleep_action": action},
    )


def _find_area_beep_policy_selects(
    hass: HomeAssistant, area_ids: set[str] | None
) -> list[State]:
    """Return active sibling `select.*_beep_policy` states matching *area_ids*."""
    try:
        ent_reg = er.async_get(hass)
    except Exception:  # noqa: BLE001 - registry APIs differ across HA versions
        return []
    try:
        dev_reg = dr.async_get(hass)
    except Exception:  # noqa: BLE001
        dev_reg = None

    matches: list[State] = []
    for state in hass.states.async_all("select"):
        if state.state in {"unavailable", "unknown"}:
            continue
        entry = ent_reg.async_get(state.entity_id) if ent_reg is not None else None
        if entry is not None and (
            entry.disabled_by is not None or entry.hidden_by is not None
        ):
            continue
        translation_key = getattr(entry, "translation_key", None)
        unique_id = str(getattr(entry, "unique_id", "") or "")
        if not (
            translation_key == "beep_policy"
            or unique_id.endswith("_beep_policy")
            or state.entity_id.endswith("_beep_policy")
        ):
            continue
        if area_ids is not None:
            ent_area = getattr(entry, "area_id", None) if entry is not None else None
            dev_id = getattr(entry, "device_id", None) if entry is not None else None
            if not ent_area and dev_id and dev_reg is not None:
                device = dev_reg.async_get(dev_id)
                ent_area = (
                    getattr(device, "area_id", None) if device is not None else None
                )
            if ent_area not in area_ids:
                continue
        matches.append(state)
    return matches


async def _async_execute_hvac_silent(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Toggle global RoomMind 24/7 silent HVAC mode or per-room AC beep policy."""
    areas, ambiguous = resolve_room_areas(hass, candidate.target_hint)
    if ambiguous:
        return LocalCapabilityResult(
            "clarify",
            f"你指的是{'、'.join(area.name for area in areas)}中的哪一个？",
            candidate=candidate,
            reason="ambiguous_area",
        )

    if len(areas) == 1 or candidate.option == "silent_automations":
        return await _async_execute_hvac_beep_policy(
            hass,
            candidate,
            area=areas[0] if len(areas) == 1 else None,
        )
    return await _async_execute_global_silent_switch(hass, candidate)


async def _async_execute_hvac_beep_policy(
    hass: HomeAssistant,
    candidate: LocalActionCandidate,
    *,
    area: ar.AreaEntry | None,
) -> LocalCapabilityResult:
    """Apply a `select.*_beep_policy` option to one room or matching ACs."""
    target_option = candidate.option or (
        "always_silent" if candidate.mute else "always_on"
    )
    area_ids = {area.id} if area is not None else None
    scope_label = area.name if area is not None else "全屋"
    select_states = [
        state
        for state in _find_area_beep_policy_selects(hass, area_ids)
        if target_option in (state.attributes.get("options") or ())
    ]
    if not select_states:
        return LocalCapabilityResult(
            "clarify",
            f"{scope_label}空调暂不支持单独设置提示音策略。",
            candidate=candidate,
            reason="beep_policy_missing",
        )
    dispatch = await _async_dispatch_service(
        hass,
        "select",
        "select_option",
        {ATTR_ENTITY_ID: [s.entity_id for s in select_states], "option": target_option},
    )
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "执行失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            matches=tuple(_match_trace(s) for s in select_states),
            reason=dispatch["error"],
        )
    speech_by_option = {
        "always_silent": f"已将{scope_label}空调设为全天静音。",
        "silent_automations": f"已将{scope_label}空调设为自动化静音。",
        "always_on": f"已将{scope_label}空调恢复提示音。",
    }
    return LocalCapabilityResult(
        "executed",
        speech_by_option.get(target_option, f"已更新{scope_label}空调提示音策略。"),
        candidate=candidate,
        service_calls=(dispatch,),
        matches=tuple(_match_trace(s) for s in select_states),
        action_trace={"control_scope": "hvac_beep_policy", "option": target_option},
    )


async def _async_execute_global_silent_switch(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Turn the global `switch.roommind_silent_hvac` master toggle on or off."""
    ent_reg = er.async_get(hass)
    entity_id = (
        ent_reg.async_get_entity_id("switch", "roommind", "roommind_silent_hvac")
        if ent_reg is not None
        else None
    ) or "switch.roommind_silent_hvac"
    state = hass.states.get(entity_id)
    if (
        state is None
        or _entity_exclusion_reason(hass, state)
        or not exposed_entities.async_should_expose(hass, "conversation", entity_id)
    ):
        return LocalCapabilityResult(
            "error",
            "全屋空调静音开关当前不可用。",
            candidate=candidate,
            reason="silent_hvac_unavailable",
        )
    dispatch = await _async_dispatch_service(
        hass,
        "switch",
        "turn_on" if candidate.mute else "turn_off",
        {ATTR_ENTITY_ID: [entity_id]},
    )
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "执行失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            matches=(_match_trace(state),),
            reason=dispatch["error"],
        )
    speech = (
        "已开启全屋空调静音，后续自动调温将保持静音。"
        if candidate.mute
        else "已关闭空调静音模式，恢复提示音。"
    )
    return LocalCapabilityResult(
        "executed",
        speech,
        candidate=candidate,
        service_calls=(dispatch,),
        matches=(_match_trace(state),),
        action_trace={
            "control_scope": "hvac_silent_global",
            "mute": bool(candidate.mute),
        },
    )


async def _async_toggle_roommind_switch(  # noqa: PLR0913
    hass: HomeAssistant,
    candidate: LocalActionCandidate,
    *,
    unique_id: str,
    fallback_entity_id: str,
    turn_on: bool,
    on_speech: str,
    off_speech: str,
    unavailable_speech: str,
    control_scope: str,
) -> LocalCapabilityResult:
    """Toggle a RoomMind switch looked up by stable unique_id."""
    ent_reg = er.async_get(hass)
    entity_id = (
        ent_reg.async_get_entity_id("switch", "roommind", unique_id)
        if ent_reg is not None
        else None
    ) or fallback_entity_id
    state = hass.states.get(entity_id)
    if (
        state is None
        or _entity_exclusion_reason(hass, state)
        or not exposed_entities.async_should_expose(hass, "conversation", entity_id)
    ):
        return LocalCapabilityResult(
            "error",
            unavailable_speech,
            candidate=candidate,
            reason=f"{control_scope}_unavailable",
        )
    dispatch = await _async_dispatch_service(
        hass,
        "switch",
        "turn_on" if turn_on else "turn_off",
        {ATTR_ENTITY_ID: [entity_id]},
    )
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "执行失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            matches=(_match_trace(state),),
            reason=dispatch["error"],
        )
    return LocalCapabilityResult(
        "executed",
        on_speech if turn_on else off_speech,
        candidate=candidate,
        service_calls=(dispatch,),
        matches=(_match_trace(state),),
        action_trace={"control_scope": control_scope, "enabled": turn_on},
    )


async def _async_execute_roommind_mode(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Set `select.roommind_<area>_climate_mode` for one room."""
    areas, ambiguous = _resolve_room_areas_with_default(
        hass, candidate.target_hint, candidate.default_area_id, allow_global_cue=False
    )
    if ambiguous or len(areas) != 1:
        return LocalCapabilityResult(
            "clarify",
            (
                f"你指的是{'、'.join(a.name for a in areas)}中的哪一个？"
                if areas
                else "你想设置哪个房间的温控模式？"
            ),
            candidate=candidate,
            reason="ambiguous_area" if areas else "room_missing",
        )
    area = areas[0]
    mode_val = candidate.option.removeprefix("mode:")
    ent_reg = er.async_get(hass)
    entity_id = (
        ent_reg.async_get_entity_id(
            "select", "roommind", f"roommind_{area.id}_climate_mode"
        )
        if ent_reg is not None
        else None
    ) or f"select.roommind_{area.id}_climate_mode"
    state = hass.states.get(entity_id)
    if state is None or state.state in {"unavailable", "unknown"}:
        return LocalCapabilityResult(
            "error",
            f"{area.name}智能温控模式当前不可用。",
            candidate=candidate,
            reason="roommind_climate_mode_unavailable",
        )
    dispatch = await _async_dispatch_service(
        hass,
        "select",
        "select_option",
        {ATTR_ENTITY_ID: [entity_id], "option": mode_val},
    )
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "执行失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            matches=(_match_trace(state),),
            reason=dispatch["error"],
        )
    mode_labels = {
        "cool_only": "仅制冷",
        "heat_only": "仅制热",
        "dry": "除湿",
        "fan_only": "仅送风",
        "auto": "自动",
    }
    label = mode_labels.get(mode_val, mode_val)
    return LocalCapabilityResult(
        "executed",
        f"已将{area.name}智能温控模式切换为{label}。",
        candidate=candidate,
        service_calls=(dispatch,),
        matches=(_match_trace(state),),
        action_trace={"control_scope": "roommind_climate_mode", "mode": mode_val},
    )


async def _async_execute_roommind_control(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    """Execute global/room RoomMind switch or mode actions deterministically."""
    if candidate.option in {"vacation_on", "vacation_off"}:
        return await _async_toggle_roommind_switch(
            hass,
            candidate,
            unique_id="roommind_vacation",
            fallback_entity_id="switch.roommind_vacation",
            turn_on=(candidate.option == "vacation_on"),
            on_speech="已开启全屋度假模式。",
            off_speech="已关闭度假模式，恢复正常温控计划。",
            unavailable_speech="全屋度假模式开关当前不可用。",
            control_scope="roommind_vacation",
        )

    if candidate.option.startswith("mode:"):
        return await _async_execute_roommind_mode(hass, candidate)

    raw_hint = str(candidate.target_hint or "")
    explicit_global = bool(_GLOBAL_SCOPE_RE.search(raw_hint) or "roommind" in raw_hint.lower())
    areas, ambiguous = (
        resolve_room_areas(hass, raw_hint)
        if explicit_global
        else _resolve_room_areas_with_default(
            hass, raw_hint, candidate.default_area_id, allow_global_cue=True
        )
    )
    if ambiguous:
        return LocalCapabilityResult(
            "clarify",
            f"你指的是{'、'.join(a.name for a in areas)}中的哪一个？",
            candidate=candidate,
            reason="ambiguous_area",
        )
    turn_on = candidate.option == "climate_control_on"
    if len(areas) == 1:
        area = areas[0]
        return await _async_toggle_roommind_switch(
            hass,
            candidate,
            unique_id=f"roommind_{area.id}_climate_control",
            fallback_entity_id=f"switch.roommind_{area.id}_climate_control",
            turn_on=turn_on,
            on_speech=f"已开启{area.name}自动温控。",
            off_speech=f"已暂停{area.name}自动温控。",
            unavailable_speech=f"{area.name}自动温控开关当前不可用。",
            control_scope="roommind_room_climate_control",
        )
    return await _async_toggle_roommind_switch(
        hass,
        candidate,
        unique_id="roommind_climate_control",
        fallback_entity_id="switch.roommind_climate_control",
        turn_on=turn_on,
        on_speech="已开启全屋自动温控。",
        off_speech="已暂停全屋自动温控，物理空调状态保持不变。",
        unavailable_speech="全屋自动温控开关当前不可用。",
        control_scope="roommind_global_climate_control",
    )


async def _async_dispatch_action(
    hass: HomeAssistant,
    candidate: LocalActionCandidate,
    matches: list[State],
    action_trace: dict[str, Any],
) -> LocalCapabilityResult:
    """Record one HA dispatch separately from physical device application."""
    service, data = _service_for_candidate(candidate, matches)
    if not service:
        return LocalCapabilityResult(
            "unsupported",
            "这个操作我还不能本地执行。",
            candidate=candidate,
            matches=tuple(_match_trace(match) for match in matches),
            reason="unsupported_action",
            action_trace=action_trace,
        )
    domain, service_name = service.split(".", 1)
    dispatch = await _async_dispatch_service(hass, domain, service_name, data)
    dispatch["control_scope"] = action_trace.get("control_scope", "device")
    if dispatch["dispatch_status"] == "failed":
        return LocalCapabilityResult(
            "error",
            "执行失败了，请稍后再试。",
            candidate=candidate,
            service_calls=(dispatch,),
            matches=tuple(_match_trace(match) for match in matches),
            reason=dispatch["error"],
            action_trace=action_trace,
        )
    if candidate.action == "room_set_temperature":
        # This is a later policy observation, separate from device application.
        state = hass.states.get(matches[0].entity_id)
        attributes = state.attributes if state else {}
        dispatch["policy_observation"] = {
            "entity_id": matches[0].entity_id,
            "observed_at": state.last_updated.isoformat() if state else None,
            "override_temperature": attributes.get("override_temperature"),
            "override_active": attributes.get("override_active"),
            "override_suppressed": attributes.get("override_suppressed"),
            "matches_request": bool(
                state
                and state.state not in {"unavailable", "unknown"}
                and attributes.get("override_active") is True
                and attributes.get("override_temperature")
                == candidate.target_temperature
            ),
        }
    return LocalCapabilityResult(
        "executed",
        _dispatch_speech(candidate, matches, dispatch),
        candidate=candidate,
        service_calls=(dispatch,),
        matches=tuple(_match_trace(match) for match in matches),
        action_trace=action_trace,
    )


async def _async_dispatch_service(
    hass: HomeAssistant, domain: str, service: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Capture the driver's existing evidence without adding a second wait loop."""
    context = Context()
    entity_ids = list(data.get(ATTR_ENTITY_ID, []))
    evidence: list[dict[str, Any]] = []

    @callback
    def capture(event: Event) -> None:
        if (
            event.data.get("context_id") == context.id
            and event.data.get("entity_id") in entity_ids
        ):
            evidence.append(deepcopy(dict(event.data)))

    # A driver may report application before the blocking HA service returns.
    unsubscribe = hass.bus.async_listen("tcl_udp_ac_command_result", capture)
    dispatch = {
        "domain": domain,
        "service": service,
        "entity_ids": entity_ids,
        "data": deepcopy(data),
        "context_id": context.id,
        "dispatch_status": "sent",
        "acceptance_status": "unknown",
        "confirmation_status": "unknown",
    }
    try:
        await hass.services.async_call(
            domain, service, data, blocking=True, context=context
        )
    except Exception as err:  # noqa: BLE001 - HA service exceptions vary by integration
        dispatch.update(dispatch_status="failed", error=type(err).__name__)
    finally:
        unsubscribe()
    covered = bool(evidence) and set(entity_ids) <= {
        item["entity_id"] for item in evidence
    }
    if covered and all(
        item.get("transport_outcome")
        in {"accepted_by_udp", "accepted_by_cloud", "accepted_by_both"}
        for item in evidence
    ):
        dispatch["acceptance_status"] = "accepted"
    if dispatch["dispatch_status"] == "sent":
        if any(item.get("outcome") == "not_confirmed" for item in evidence):
            dispatch["confirmation_status"] = "not_confirmed"
        elif covered and all(item.get("outcome") == "applied" for item in evidence):
            dispatch["confirmation_status"] = "confirmed"
    return {**dispatch, "integration_evidence": list(evidence)}


async def _async_execute_all_targets(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    matches: list[State] = []
    excluded_entities: list[dict[str, str]] = []
    for state in hass.states.async_all(candidate.domain):
        exclusion_reason = _entity_exclusion_reason(hass, state)
        if exclusion_reason:
            excluded_entities.append(
                {
                    "entity_id": state.entity_id,
                    "reason": exclusion_reason,
                }
            )
            continue
        matches.append(state)
    trace = {
        "target_scope": "all",
        "excluded_entities": excluded_entities[:32],
    }
    if not matches:
        return LocalCapabilityResult(
            "clarify",
            _missing_target_speech(candidate),
            candidate=candidate,
            reason="no_matching_entity",
            action_trace=trace,
        )
    actionable: list[State] = []
    skipped_entities: list[dict[str, str]] = []
    for state in matches:
        satisfied_reason = _already_satisfied_reason(candidate, state)
        if satisfied_reason:
            skipped_entities.append(
                {"entity_id": state.entity_id, "reason": satisfied_reason}
            )
            continue
        actionable.append(state)
    trace["skipped_entities"] = skipped_entities[:32]
    if not actionable:
        return LocalCapabilityResult(
            "executed",
            _already_satisfied_speech(candidate),
            candidate=candidate,
            matches=tuple(_match_trace(match) for match in matches),
            action_trace={
                **trace,
                "attempted_count": 0,
                "succeeded_count": 0,
                "failed_count": 0,
                "failed_entities": [],
            },
        )
    service, _data = _service_for_candidate(candidate, actionable)
    if not service:
        return LocalCapabilityResult(
            "unsupported",
            "这个操作我还不能本地执行。",
            candidate=candidate,
            matches=tuple(_match_trace(match) for match in matches),
            reason="unsupported_action",
            action_trace=trace,
        )
    domain, service_name = service.split(".", 1)
    semaphore = asyncio.Semaphore(BULK_ACTION_MAX_CONCURRENCY)
    service_calls = tuple(
        await asyncio.gather(
            *(
                _async_call_bulk_target(
                    hass,
                    candidate,
                    state,
                    domain=domain,
                    service_name=service_name,
                    semaphore=semaphore,
                )
                for state in actionable
            )
        )
    )
    failed_entities = [
        {
            "entity_id": dispatch["entity_ids"][0],
            "reason": dispatch["error"],
            "context_id": dispatch["context_id"],
            "dispatch_status": "failed",
        }
        for dispatch in service_calls
        if dispatch["dispatch_status"] == "failed"
    ]
    succeeded_count = len(service_calls) - len(failed_entities)
    trace.update(
        {
            "attempted_count": len(actionable),
            "succeeded_count": succeeded_count,
            "failed_count": len(failed_entities),
            "failed_entities": failed_entities[:32],
        }
    )
    if not succeeded_count:
        status, reason = "error", "all_targets_failed"
        speech = "执行失败了，请稍后再试。"
    elif failed_entities:
        status, reason = "partial", "partial_failure"
        speech = _partial_success_speech(
            candidate,
            succeeded_count=succeeded_count,
            failed_count=len(failed_entities),
        )
    else:
        status, reason = "executed", ""
        speech = _dispatch_speech(candidate, matches)
    return LocalCapabilityResult(
        status,
        speech,
        candidate=candidate,
        service_calls=service_calls,
        matches=tuple(_match_trace(match) for match in matches),
        reason=reason,
        action_trace=trace,
    )


async def _async_call_bulk_target(  # noqa: PLR0913 - explicit service context.
    hass: HomeAssistant,
    candidate: LocalActionCandidate,
    state: State,
    *,
    domain: str,
    service_name: str,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    _service, data = _service_for_candidate(candidate, [state])
    async with semaphore:
        return await _async_dispatch_service(hass, domain, service_name, data)


async def _async_execute_assistant_volume(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> LocalCapabilityResult:
    entity_ids = [
        entity_id
        for entity_id in ASSISTANT_VOLUME_ENTITIES
        if hass.states.get(entity_id)
    ]
    if not entity_ids or not hass.services.has_service("input_number", "set_value"):
        return LocalCapabilityResult(
            "clarify",
            "我说话音量控制还没有配置好。",
            candidate=candidate,
            reason="assistant_volume_unconfigured",
        )
    service_calls: list[dict[str, Any]] = []
    requested_level = (
        candidate.volume_level if candidate.volume_level is not None else 0.5
    )
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        value = _bounded_assistant_volume_value(state, requested_level)
        await hass.services.async_call(
            "input_number",
            "set_value",
            {ATTR_ENTITY_ID: [entity_id], "value": value},
            blocking=True,
        )
        service_calls.append(
            {
                "domain": "input_number",
                "service": "set_value",
                "entity_ids": [entity_id],
                "value": value,
            }
        )
    verified_state = {
        entity_id: (state.state if (state := hass.states.get(entity_id)) else "")
        for entity_id in entity_ids
    }
    return LocalCapabilityResult(
        "executed",
        "已请求调整播报音量。",
        candidate=candidate,
        service_calls=tuple(service_calls),
        action_trace={
            "adapter": "ha_input_number",
            "target": "assistant_voice",
            "requested_level": requested_level,
            "status": "executed",
            "verified_state": verified_state,
        },
    )


def _resolve_entities(
    hass: HomeAssistant, candidate: LocalActionCandidate
) -> list[State]:
    frame = _resolve_device_frame(hass, candidate)
    committed_ids = _committed_entity_ids(frame)
    if committed_ids:
        return [
            state
            for entity_id in committed_ids
            if (state := hass.states.get(entity_id)) is not None
        ]
    candidate_ids = _candidate_entity_ids(frame)
    if candidate_ids:
        return [
            state
            for entity_id in candidate_ids
            if (state := hass.states.get(entity_id)) is not None
        ][:12]

    # Fallback for unusual domains or registry states not indexed by the
    # resolution kernel yet.
    states = [
        state
        for state in hass.states.async_all(candidate.domain)
        if not _entity_exclusion_reason(hass, state)
    ]
    if candidate.area:
        states = [
            state
            for state in states
            if candidate.area in _entity_area_names(hass, state.entity_id)
            or candidate.area in _normalize(_state_name(state))
        ]
    hint = _normalize(candidate.target_hint)
    if hint:
        strong = [
            state
            for state in states
            if hint in _normalize(_state_name(state))
            or any(
                part and part in _normalize(_state_name(state))
                for part in _hint_parts(hint)
            )
        ]
        if strong:
            states = strong
    if not candidate.area and len(states) > 1:
        exact = [
            state
            for state in states
            if _normalize(_state_name(state)) in _hint_parts(hint)
        ]
        if exact:
            states = exact
    return states[:12]


def _states_for_candidate_ids(
    hass: HomeAssistant,
    entity_ids: tuple[str, ...],
) -> list[State]:
    return [
        state
        for entity_id in entity_ids
        if (state := hass.states.get(entity_id)) is not None
    ]


def _resolve_device_frame(
    hass: HomeAssistant,
    candidate: LocalActionCandidate,
) -> SemanticResolutionFrame:
    states = tuple(
        DeviceReference(
            id=state.entity_id,
            name=_state_name(state),
            domain=candidate.domain,
            areas=_entity_area_names(hass, state.entity_id),
            aliases=(_state_name(state),),
            state=state.state,
        )
        for state in hass.states.async_all(candidate.domain)
        if not _entity_exclusion_reason(hass, state)
    )
    return resolve_device_referent(
        raw_text=candidate.target_hint,
        domain=candidate.domain,
        action=candidate.action,
        devices=states,
        area=candidate.area,
    )


def _committed_entity_ids(frame: SemanticResolutionFrame) -> tuple[str, ...]:
    if frame.commitment.state != "execute":
        return ()
    for referent in frame.referents:
        if referent.slot == "target_device" and referent.candidates:
            return (referent.candidates[0].id,)
    return ()


def _candidate_entity_ids(frame: SemanticResolutionFrame) -> tuple[str, ...]:
    for referent in frame.referents:
        if referent.slot == "target_device":
            return tuple(candidate.id for candidate in referent.candidates)
    return ()


def _resolution_action_trace(frame: SemanticResolutionFrame) -> dict[str, Any]:
    referent = frame.referents[0] if frame.referents else None
    candidates = referent.candidates if referent else ()
    return {
        "resolution_frame": frame.as_dict(),
        "commitment_decision": frame.commitment.as_dict(),
        "referent_status": referent.status if referent else "",
        "candidate_scores": [candidate.as_dict() for candidate in candidates],
        "top_candidate": candidates[0].as_dict() if candidates else {},
    }


def _entity_area_names(hass: HomeAssistant, entity_id: str) -> tuple[str, ...]:
    try:
        entity_reg = er.async_get(hass)
        area_reg = ar.async_get(hass)
        device_reg = dr.async_get(hass)
        entry = entity_reg.async_get(entity_id)
        area_ids: list[str] = []
        if entry is not None:
            if entry.area_id:
                area_ids.append(entry.area_id)
            if entry.device_id:
                device = device_reg.async_get(entry.device_id)
                if device and device.area_id:
                    area_ids.append(device.area_id)
        names: list[str] = []
        for area_id in area_ids:
            area = area_reg.async_get_area(area_id)
            if area and area.name:
                names.append(area.name)
        return tuple(names)
    except Exception:  # noqa: BLE001 - registry APIs differ across HA versions
        return ()


def _entity_exclusion_reason(  # noqa: PLR0911 - explicit exclusion states.
    hass: HomeAssistant, state: State
) -> str:
    """Return why an entity must not be a user-facing control target."""
    if state.state in {"unavailable", "unknown"}:
        return state.state
    try:
        entry = er.async_get(hass).async_get(state.entity_id)
    except Exception:  # noqa: BLE001 - registry APIs differ across HA versions
        return ""
    if entry is None:
        return ""
    if entry.disabled_by is not None:
        return "disabled"
    if entry.hidden_by is not None:
        return "hidden"
    if entry.entity_category is not None:
        category = getattr(entry.entity_category, "value", entry.entity_category)
        return f"entity_category:{category}"
    return ""


def _service_for_candidate(  # noqa: PLR0911 - explicit HA service mapping.
    candidate: LocalActionCandidate, matches: list[State]
) -> tuple[str, dict[str, Any]]:
    entity_ids = [state.entity_id for state in matches]
    if candidate.action == "turn_on":
        return f"{candidate.domain}.turn_on", {ATTR_ENTITY_ID: entity_ids}
    if candidate.action == "turn_off":
        return f"{candidate.domain}.turn_off", {ATTR_ENTITY_ID: entity_ids}
    if candidate.action == "brightness_up":
        return "light.turn_on", {ATTR_ENTITY_ID: entity_ids, "brightness_step_pct": 20}
    if candidate.action == "brightness_down":
        return "light.turn_on", {ATTR_ENTITY_ID: entity_ids, "brightness_step_pct": -20}
    if candidate.action in {"climate_set_temperature", "room_set_temperature"}:
        return (
            "climate.set_temperature",
            {
                ATTR_ENTITY_ID: entity_ids,
                "temperature": candidate.target_temperature,
            },
        )
    if candidate.action == "volume_up":
        return "media_player.volume_up", {ATTR_ENTITY_ID: entity_ids}
    if candidate.action == "volume_down":
        return "media_player.volume_down", {ATTR_ENTITY_ID: entity_ids}
    if candidate.action == "volume_set":
        return (
            "media_player.volume_set",
            {
                ATTR_ENTITY_ID: entity_ids,
                "volume_level": candidate.volume_level
                if candidate.volume_level is not None
                else 0.5,
            },
        )
    if candidate.action == "volume_mute":
        return (
            "media_player.volume_mute",
            {ATTR_ENTITY_ID: entity_ids, "is_volume_muted": bool(candidate.mute)},
        )
    return "", {}


def _dispatch_speech(
    candidate: LocalActionCandidate,
    matches: list[State],
    dispatch: dict[str, Any] | None = None,
) -> str:
    """Service completion establishes dispatch, not physical application."""
    dispatch = dispatch or {}
    confirmation_status = dispatch.get("confirmation_status", "unknown")
    label = (
        f"所有{_domain_label(candidate.domain)}"
        if _targets_all_entities(candidate)
        else _target_label(candidate, matches)
    )
    action = {
        "turn_on": "打开",
        "turn_off": "关闭",
        "brightness_up": "调亮",
        "brightness_down": "调暗",
        "volume_up": "调高音量",
        "volume_down": "调低音量",
        "volume_set": "调整音量",
        "volume_mute": "静音" if candidate.mute else "取消静音",
    }.get(candidate.action, "操作")
    if candidate.action in {"climate_set_temperature", "room_set_temperature"}:
        temperature = _format_temperature(candidate.target_temperature)
        policy = dispatch.get("policy_observation", {})
        if candidate.action == "room_set_temperature" and policy.get("matches_request"):
            suffix = "当前离家策略仍优先。" if policy.get("override_suppressed") else ""
            return f"{label}已保存为{temperature}度。{suffix}"
        if confirmation_status == "confirmed":
            return f"{label}已回报设定 {temperature} 度。"
        return f"已请求将{label}设为{temperature}度。"
    if confirmation_status == "confirmed":
        return f"{label}已回报请求的状态。"
    return f"已向{label}发送{action}请求。"


def _partial_success_speech(
    candidate: LocalActionCandidate,
    *,
    succeeded_count: int,
    failed_count: int,
) -> str:
    action = {
        "turn_on": "打开",
        "turn_off": "关闭",
        "brightness_up": "调亮",
        "brightness_down": "调暗",
        "climate_set_temperature": "设置",
    }.get(candidate.action, "操作")
    label = _domain_label(candidate.domain)
    return (
        f"已向 {succeeded_count} 个{label}发送{action}请求，{failed_count} 个发送失败。"
    )


def _already_satisfied_reason(
    candidate: LocalActionCandidate,
    state: State,
) -> str:
    if candidate.action == "turn_on" and state.state == "on":
        return "already_on"
    if candidate.action == "turn_off" and state.state == "off":
        return "already_off"
    return ""


def _already_satisfied_speech(candidate: LocalActionCandidate) -> str:
    state = "打开" if candidate.action == "turn_on" else "关闭"
    return f"所有{_domain_label(candidate.domain)}已经{state}。"


def _format_temperature(value: float | None) -> str:
    if value is None:
        return ""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _target_label(candidate: LocalActionCandidate, matches: list[State]) -> str:
    if len(matches) == 1:
        return _state_name(matches[0])
    if candidate.area:
        return f"{candidate.area}{_domain_label(candidate.domain)}"
    return _domain_label(candidate.domain)


def _missing_target_speech(candidate: LocalActionCandidate) -> str:
    label = _domain_label(candidate.domain) if candidate.domain else "目标设备"
    if candidate.area:
        return f"我没找到{candidate.area}的{label}。"
    return f"你想操作哪个{label}？"


def _ambiguous_target_speech(
    candidate: LocalActionCandidate, matches: Iterable[State]
) -> str:
    names = "、".join(_state_name(state) for state in list(matches)[:3])
    label = _domain_label(candidate.domain) if candidate.domain else "设备"
    return f"找到多个{label}：{names}。你想操作哪一个？"


def _match_trace(state: State) -> dict[str, str]:
    return {
        "entity_id": state.entity_id,
        "name": _state_name(state),
        "state": state.state,
    }


def _needs_single_target(candidate: LocalActionCandidate) -> bool:
    return candidate.domain == "media_player" or not candidate.area


def _targets_all_entities(candidate: LocalActionCandidate) -> bool:
    return candidate.target_scope == "all"


def _target_scope(text: str, *, domain: str) -> TargetScope:
    normalized = _normalize(text)
    label = _domain_label(domain)
    if any(
        phrase in normalized
        for phrase in (
            f"{quantifier}{particle}{label}"
            for quantifier in ("所有", "全部", "每个", "每一")
            for particle in ("", "的")
        )
    ):
        return "all"
    if _area_from_text(text):
        return "area"
    return "single"


def _bounded_assistant_volume_value(state: State | None, level: float) -> float:
    minimum = _float_attr(state, "min", 0.0)
    maximum = _float_attr(state, "max", 1.0)
    if maximum > 1.0 and 0.0 <= level <= 1.0:
        return minimum + ((maximum - minimum) * level)
    return max(minimum, min(maximum, level))


def _float_attr(state: State | None, name: str, default: float) -> float:
    try:
        return float((state.attributes if state else {}).get(name, default))
    except (TypeError, ValueError):
        return default


def _domain_from_text(normalized: str) -> str:
    if any(word in normalized for word in ("灯", "灯光", "照明")):
        return "light"
    if any(word in normalized for word in ("空调", "温控", "恒温器", "暖气")):
        return "climate"
    if any(word in normalized for word in ("风扇", "循环扇")):
        return "fan"
    if any(
        word in normalized
        for word in ("音箱", "播放器", "homepod", "喇叭", "扬声器", "电视", "媒体")
    ):
        return "media_player"
    if "开关" in normalized:
        return "switch"
    return ""


def _domain_label(domain: str) -> str:
    return {
        "light": "灯",
        "climate": "空调",
        "fan": "风扇",
        "switch": "开关",
        "media_player": "播放器",
    }.get(domain, "设备")


def _area_from_text(text: str) -> str:
    for area in sorted(_AREA_HINTS, key=len, reverse=True):
        if area in text:
            return area
    return ""


def _target_hint(text: str) -> str:
    normalized = _normalize(text)
    for word in (
        "打开",
        "开启",
        "关闭",
        "关掉",
        "关上",
        "关了",
        "开了",
        "开一下",
        "关一下",
        "调亮",
        "调暗",
        "调高",
        "调低",
        "调大",
        "调小",
        "音量",
        "最大",
        "最小",
        "静音",
        "把",
        "到",
    ):
        normalized = normalized.replace(word, "")
    return normalized


def _volume_level_from_text(normalized: str) -> float | None:
    if "最大" in normalized or "最高" in normalized:
        return 1.0
    if "最小" in normalized or "最低" in normalized:
        return 0.0
    match = re.search(r"(\d{1,3})%", normalized)
    if match:
        return max(0.0, min(1.0, int(match.group(1)) / 100))
    return None


def _state_name(state: State) -> str:
    return str(state.attributes.get("friendly_name") or state.name or state.entity_id)


def _hint_parts(hint: str) -> tuple[str, ...]:
    return tuple(
        part
        for part in re.split(r"(灯|空调|温控|恒温器|暖气|音箱|播放器|开关|风扇)", hint)
        if part
    )


def _normalize(text: str) -> str:
    return _NORMALIZE_RE.sub("", str(text or "")).lower()
