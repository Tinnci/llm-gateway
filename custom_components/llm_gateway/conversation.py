"""Conversation agent for the LLM Gateway integration."""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from homeassistant.components import conversation
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT, MATCH_ALL
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.helpers.intent import IntentResponse
from homeassistant.helpers.json import json_dumps
from homeassistant.util import ulid
from voluptuous_openapi import UNSUPPORTED as VOL_UNSUPPORTED
from voluptuous_openapi import convert

try:
    import probatio
except ImportError:  # pragma: no cover - HA < 2026.11
    probatio = None

from .api import (
    LLMGatewayClient,
    LLMGatewayError,
    ToolChoice,
    _strip_inline_tool_syntax,
)
from .capabilities import (
    MultiIntentPlan,
    RouteDecision,
    decide_route,
    detect_utterance_language,
    environment_metric_from_text,
    has_weather_advice_intent,
    plan_multi_intent,
)
from .calendar_tools import try_answer_local_time_calendar
from .confidence import (
    assess_routing_confidence,
    evaluate_local_answer_confidence,
)
from .const import (
    CONF_TEMPERATURE,
    CONF_TOP_P,
    CONF_TRACE_INCLUDE_RAW_MESSAGES,
    DEEP_TASK_ACK_SPEECH,
    DOMAIN,
    GATEWAY_ERROR_SPEECH,
    LOGGER,
    MAX_TOOL_ITERATIONS,
    RECOMMENDED_TEMPERATURE,
    RECOMMENDED_TOP_P,
    TOOL_LOOP_ERROR_SPEECH,
    TOOL_LOOP_GUARD_SPEECH,
)
from .context import (
    ExistingContextContributor,
    MemoryContextContributor,
    StaticContextContributor,
    TimeContextContributor,
    TurnContextComposer,
    TurnContextRequest,
)
from .dialogue import (
    DialogueFrameStack,
    dialogue_pending_key,
    interaction_state_for_policy_block,
    resolve_dialogue_transaction,
    resolve_room_query_followup,
)
from .feedback import (
    VoiceFeedbackPolicy,
    feedback_trace_attrs,
)
from .first_response import (
    FirstResponseDecision,
    decide_first_response,
    stable_fact_answer,
)
from .grounding import (
    GroundingResult,
    initial_grounding_result,
)
from .ha_tool_names import canonical_ha_tool_name
from .history_policy import bound_model_messages, content_to_messages
from .policy import (
    effective_allowed_tools,
    should_force_search_in_voice_path,
    validate_tool_call,
)
from .providers import (
    async_chat_completion_with_fallback,
    async_stream_chat_completion_with_fallback,
)
from .resolution import (
    SemanticResolutionFrame,
    resolution_frame_from_entity_resolution,
    weather_resolution_frame,
)
from .room_context import read_area_observation
from .router import (
    ModelRoute,
    legacy_model_from_options,
    parse_extra_body,
    select_model_route,
)
from .search import (
    SEARCH_TOOL_NAME,
    mark_external_tool_calls,
)
from .genui_tools import GENUI_TOOL_NAME, async_publish_ui_card
from .household_mode import HOUSEHOLD_MODE_TOOL_NAME
from .intercom_tools import INTERCOM_TOOL_NAME
from .roommind_tools import ROOMMIND_CONTROL_TOOL_NAME, ROOMMIND_STATUS_TOOL_NAME
from .static_context import render_device_inventory
from .timer_tools import TIMER_TOOL_NAME
from .todo_tools import (
    TODO_ADD_TOOL_NAME,
    TODO_COMPLETE_TOOL_NAME,
    TODO_GET_TOOL_NAME,
    TODO_REMOVE_TOOL_NAME,
)
from .tools_registry import (
    build_external_tool_specs,
    enabled_external_tools,
    execute_external_tools,
    find_external_tool,
)
from .traces import TraceTurn
from .turn_loops import (
    ClarificationDialogueLoop,
    DeterministicCapabilityLoop,
    LocalLiveContextLoop,
    TurnLoopContext,
    TurnLoopServices,
    run_turn_loop,
    select_turn_loop,
)
from .voice_controls import async_handle_voice_runtime_command
from .voice_text import (
    enforce_output_contract,
    markdown_to_spoken_text,
    output_contract_error_speech,
    output_contract_reason_label,
)
from .weather_context import (
    WeatherContextProvider,
    format_forecast_for_llm,
    render_weather_context_answer,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .config_entry import LLMGatewayConfigEntry
    from .runtime import LLMGatewayRuntimeData, TurnToken

VOICE_RESPONSE_CONTRACT = """Voice response contract:
- Final assistant content is spoken aloud, so use plain text rather than Markdown.
- Do not wrap quotations, poems, entity names, or short facts in code fences.
- Use code fences only when the user explicitly asks for code.
- Use search_web only when current external information is required or the user
  explicitly asks to search. Stable facts may be answered without web search.
- RoomMind switches (全屋自动温控/全局温控开关, 房间自动温控, 度假模式, 空调静音)
  toggle smart HVAC policy or beeps without directly turning physical AC units on/off;
  when RoomMind is active in the current room, use `roommind_control` (`set_override`,
  `clear_override`, `set_climate_mode`, `set_climate_control`, `sleep_action`) or `climate.roommind_*_comfort`
  instead of commanding raw `climate.*` setpoints, and use `roommind_get_status` for RoomMind status/diagnosing;
  target raw `climate.*` AC entities only when RoomMind is paused/unconfigured or hardware power is explicitly requested.
- Keep the spoken answer concise; put long details in the Home Assistant panel.
- Always reply in the same language as the user's latest utterance (reply in English when the user speaks English; reply in Chinese when the user speaks Chinese).
- Never claim you created, modified, cancelled, or checked live To-Do items, timers, or home devices unless a tool call actually succeeded in this turn; if no tool is available for the request, state so plainly without fabricating results.
"""

_MUTATION_CLAIM_RE = re.compile(
    r"(?:已(?:经)?(?:把|将|为您|帮你|为你|成功)?(?:添加|新增|加入|写入|创建|修改|编辑|更新|删除|移除|标记|完成|清除|清空|打开|关闭|调到|调高|调低|设置|取消|停止|开启|切换|返回|广播))"
    r"|(?:\b(?:I(?:'ve| have| just)?|it(?:'s| has) been|successfully)\s+(?:added|created|edited|updated|deleted|removed|marked|completed|cleared|turned\s+(?:on|off)|set|updated|cancelled|canceled|stopped|switched|returned\s+to)\b)",
    re.IGNORECASE,
)
_USER_MUTATION_INTENT_RE = re.compile(
    r"(?:添加|新增|新建|编辑|修改|删除|移除|清除|清空|打开|关闭|关掉|调|设置|标记|完成|取消|广播)"
    r"|\b(?:add|put|create|edit|delete|remove|clear|turn\s+(?:on|off)|set|cancel)\b",
    re.IGNORECASE,
)

_LEADING_WAKEWORD_RE = re.compile(
    r"^\s*(?:hey\s+|ok\s+|hi\s+)?(?:alexa|艾莉克莎|阿莱克莎)(?:[\s,，:：.!！。]+|$)",
    re.IGNORECASE,
)
_FOLLOWUP_FILLER_NOISE_RE = re.compile(
    r"^(?:[嗯啊哦呃唉额诶哈嘛呢吧呀]+|uh+|um+|ah+|oh+|hmm+|er+)[，。,.!！？?\s]*$",
    re.IGNORECASE,
)


def is_followup_filler_noise(text: str) -> bool:
    """Return True when follow-up capture only picked up brief acoustic filler/noise."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return True
    if all(ch in "，。,.!！？?…~～-—_ \t" for ch in cleaned):
        return True
    return bool(_FOLLOWUP_FILLER_NOISE_RE.fullmatch(cleaned))


def strip_leading_wakeword(text: str) -> str:
    """Strip a leading wakeword prefix from One-Shot utterances when a command follows."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return cleaned
    match = _LEADING_WAKEWORD_RE.match(cleaned)
    if not match:
        return cleaned
    remainder = cleaned[match.end() :].strip()
    return remainder if remainder else cleaned


LIVE_CONTEXT_TOOL_NAME = "GetLiveContext"
_LIVE_CONTEXT_ENTITY_HINT_TERMS = (
    "天气",
    "空气质量",
    "温度",
    "湿度",
    "pm2.5",
    "pm25",
    "co2",
    "tvoc",
    "eco2",
)
_GENERIC_LIVE_CONTEXT_NAMES = {
    "天气",
    "空气质量",
    "温度",
    "湿度",
    "pm2.5",
    "pm25",
    "co2",
    "tvoc",
    "eco2",
}
_HOME_AREA_HINTS = {"卧室", "客厅", "餐厅", "厨房", "书房", "卫生间", "阳台"}
WEATHER_CONTEXT_FALLBACK_SPEECH = "暂时没有本地天气数据。"
HOME_STATE_FALLBACK_SPEECH = "暂时没有本地状态数据。"
HIGH_RISK_FALLBACK_SPEECH = "这个需要确认。"
SAME_TOOL_SAME_ARGS_LIMIT = 1
FORCED_FINAL_CONTRACT = """Tool loop guard:
Use the tool results already present in this conversation and provide the final
spoken answer now. Do not call any more tools. If the available local/live
context is insufficient, say that briefly instead of searching or retrying.
"""
OUTPUT_CONTRACT_REPAIR_CONTRACT = """Voice output repair contract:
- You are repairing one unsafe final response before it is spoken aloud.
- Return only the corrected spoken answer, in the user's language.
- Use plain text, no Markdown, no tool protocol, no internal reasoning.
- Keep it concise: at most two short sentences.
- If the provided context is insufficient, say that the answer generation failed
  and the user should try again. Do not invent details.
"""
OUTPUT_REPAIR_MAX_TOKENS = 220
OUTPUT_REPAIR_TIMEOUT_S = 20
OUTPUT_REPAIR_CONTEXT_CHARS = 1800
OUTPUT_REPAIR_UNSAFE_CHARS = 900
_SEARCH_CONTINUE_RE = re.compile(
    r"^(?:好的|好|是的|是|对|嗯|行|可以|请|麻烦)?[，,、\s]*(?:请(?:你)?|帮我)?(?:继续|再)?(?:查询|查一下|搜一下|搜索|查查|帮我查)[吧呀吗？?。！!\s]*$"
)
_SEARCH_OFFER_AFFIRM_RE = re.compile(
    r"^(?:好的|好|是的|对|嗯|可以|行|继续)[。！!？?\s]*$"
)
_ASSISTANT_SEARCH_OFFER_RE = re.compile(r"(?:查询|搜索|查一下|帮您查|帮你查)")


def _apply_search_offer_followup(
    text: str,
    chat_log: conversation.ChatLog,
    route_decision: RouteDecision,
) -> RouteDecision:
    """Upgrade affirmative search continuations when the prior assistant offered search."""
    if route_decision.task_family not in {"unknown_or_ambiguous", "general_conversation"}:
        return route_decision
    stripped = str(text or "").strip()
    is_explicit_continue = bool(_SEARCH_CONTINUE_RE.search(stripped))
    is_bare_affirm = bool(_SEARCH_OFFER_AFFIRM_RE.search(stripped))
    if not (is_explicit_continue or is_bare_affirm):
        return route_decision

    prev_assistant = ""
    for item in reversed(chat_log.content[:-1]):
        if getattr(item, "role", "") == "assistant" and getattr(item, "content", None):
            prev_assistant = str(item.content)
            break
    if not is_explicit_continue and not _ASSISTANT_SEARCH_OFFER_RE.search(prev_assistant):
        return route_decision

    return RouteDecision(
        task_family="external_current_info",
        task_type="search_needed",
        confidence=0.86,
        requires_external_info=True,
        requires_llm=True,
        allowed_tools=("search_web",),
        next_action="search",
        route="mid",
        matched_capability="external_current_info",
        metadata={**route_decision.metadata, "followup_search_offer": True},
    )


def _should_bypass_multi_intent(plan: MultiIntentPlan) -> bool:
    """Do not force-split a cohesive non-mutating question into separate subtasks."""
    if not plan.is_multi_intent:
        return False
    non_splitting_families = {
        "stable_knowledge",
        "general_conversation",
        "external_current_info",
        "unknown_or_ambiguous",
        "content_generation",
    }
    return all(
        subtask.route_decision.task_family in non_splitting_families
        and not subtask.route_decision.requires_live_home_context
        for subtask in plan.subtasks
    )


INVENTORY_TASK_TYPES = {
    "device_inventory_query",
    "area_inventory_query",
    "domain_inventory_query",
    "capability_query",
    "exposed_context_query",
}


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required by the platform signature
    entry: LLMGatewayConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the conversation entity."""
    async_add_entities([LLMGatewayConversationEntity(entry)])


_UNSUPPORTED_TOP_LEVEL_SCHEMA_KEYS = frozenset(
    {"oneOf", "anyOf", "allOf", "enum", "not"}
)


def _is_unsupported_sentinel(value: object) -> bool:
    """Return True when a schema converter emitted an UNSUPPORTED sentinel."""
    if value is VOL_UNSUPPORTED:
        return True
    if probatio is not None and value is getattr(probatio, "UNSUPPORTED", None):
        return True
    return type(value).__name__ == "_Unsupported"


def _sanitize_json_schema(value: object) -> object:
    """Recursively strip unsupported sentinel objects from tool JSON schemas."""
    if isinstance(value, dict):
        return {
            key: _sanitize_json_schema(item)
            for key, item in value.items()
            if not _is_unsupported_sentinel(item)
        }
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_json_schema(item)
            for item in value
            if not _is_unsupported_sentinel(item)
        ]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _format_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> dict[str, Any]:
    """Convert an HA LLM tool into an OpenAI function-tool spec."""
    if probatio is not None and hasattr(probatio, "to_openapi"):
        schema = probatio.to_openapi(
            tool.parameters,
            custom_serializer=custom_serializer,
            openapi_version="3.1.0",
        )
    else:
        schema = convert(tool.parameters, custom_serializer=custom_serializer)
    if isinstance(schema, dict) and _UNSUPPORTED_TOP_LEVEL_SCHEMA_KEYS.intersection(
        schema
    ):
        schema = {
            key: item
            for key, item in schema.items()
            if key not in _UNSUPPORTED_TOP_LEVEL_SCHEMA_KEYS
        }
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": _sanitize_json_schema(schema),
        },
    }


_content_to_messages = content_to_messages
"""Backwards-compatible alias; converter lives in history_policy."""


def _parse_tool_calls(
    raw: list[dict[str, Any]] | None,
    user_text: str = "",
) -> list[llm.ToolInput]:
    """Parse OpenAI tool_calls into HA ToolInput objects."""
    if not raw:
        return []
    calls: list[llm.ToolInput] = []
    for call in raw:
        function = call.get("function") or {}
        arguments = function.get("arguments") or "{}"
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
        except ValueError:
            LOGGER.warning("Could not parse tool arguments: %s", arguments)
            args = {}
        tool_name = function.get("name", "")
        calls.append(
            llm.ToolInput(
                id=call.get("id") or ulid.ulid_now(),
                tool_name=tool_name,
                tool_args=_normalize_tool_args(tool_name, args, user_text=user_text),
            )
        )
    return mark_external_tool_calls(calls)


_MULTI_ITEM_MIN = 2


def _normalize_tool_args(
    tool_name: str,
    args: object,
    *,
    user_text: str = "",
) -> dict[str, Any]:
    """Normalize model tool args before HA tool execution."""
    normalized = dict(args) if isinstance(args, dict) else {}
    if canonical_ha_tool_name(tool_name) == LIVE_CONTEXT_TOOL_NAME:
        if normalized.get("name") == LIVE_CONTEXT_TOOL_NAME:
            normalized.pop("name", None)
        area = normalized.get("area")
        if isinstance(area, str) and _looks_like_live_context_entity_hint(area):
            normalized.setdefault("name", area)
            normalized.pop("area", None)
        elif (
            isinstance(area, str)
            and _looks_like_weather_state_text(user_text)
            and area not in _HOME_AREA_HINTS
        ):
            normalized.pop("area", None)
        name = normalized.get("name")
        if isinstance(name, str) and _is_generic_live_context_name(name):
            normalized.pop("name", None)
        if user_text:
            conf = assess_routing_confidence(user_text)
            if conf.should_escalate_to_llm:
                normalized.pop("name", None)
                if (
                    len(conf.distinct_areas) >= _MULTI_ITEM_MIN
                    or len(conf.distinct_domains) >= _MULTI_ITEM_MIN
                    or any(
                        kw in user_text for kw in ("全屋", "静音", "度假", "哪个房间")
                    )
                ):
                    normalized.pop("area", None)
                if len(conf.distinct_domains) >= _MULTI_ITEM_MIN:
                    normalized.pop("domain", None)
    return normalized


def _looks_like_live_context_entity_hint(value: str) -> bool:
    normalized = _normalize_live_context_hint(value)
    return any(term in normalized for term in _LIVE_CONTEXT_ENTITY_HINT_TERMS)


def _is_generic_live_context_name(value: str) -> bool:
    normalized = _normalize_live_context_hint(value)
    if normalized in _GENERIC_LIVE_CONTEXT_NAMES:
        return True
    has_specific_metric = any(
        metric in normalized
        for metric in ("pm2.5", "pm25", "co2", "tvoc", "eco2", "温度", "湿度")
    )
    return not has_specific_metric and (
        "天气" in normalized or "空气质量" in normalized
    )


def _looks_like_weather_state_text(value: str) -> bool:
    normalized = _normalize_live_context_hint(value)
    return any(
        term in normalized
        for term in ("天气", "空气质量", "pm2.5", "pm25", "雾霾", "气温")
    )


def _normalize_live_context_hint(value: str) -> str:
    normalized = value.strip().lower().replace(" ", "").replace("．", ".")
    return normalized.replace("pm2点5", "pm2.5").replace("pm₂.₅", "pm2.5")


def _is_action_tool(tool_name: str) -> bool:
    """Return whether a built-in Assist tool changes Home Assistant state."""
    return canonical_ha_tool_name(tool_name).startswith("Hass")


def _fix_homophone_device_aliases(hass: HomeAssistant, text: str) -> str:
    """Repair common Chinese ASR homophones in voice utterances."""
    fixed = (
        str(text or "")
        .replace("代办", "待办")
        .replace("记时器", "计时器")
        .replace("即时器", "计时器")
        .replace("倒记时", "倒计时")
        .replace("购屋清单", "购物清单")
    )
    if "采光灯" not in fixed:
        return fixed
    states = getattr(getattr(hass, "states", None), "async_all", None)
    if not callable(states):
        return fixed
    lights = list(states("light"))
    has_color = any(
        "彩光灯" in str(st.attributes.get("friendly_name") or "") or "彩光灯" in st.entity_id
        for st in lights
    )
    has_daylight = any(
        "采光灯" in str(st.attributes.get("friendly_name") or "") or "采光灯" in st.entity_id
        for st in lights
    )
    if has_color and not has_daylight:
        return fixed.replace("采光灯", "彩光灯")
    return fixed


def _tool_choice_for_turn(  # noqa: PLR0913
    user_text: str,
    tools: list[dict[str, Any]] | None,
    *,
    force_tool_call: bool,
    force_live_context: bool = False,
    require_grounding: bool = True,
    route_decision: RouteDecision | None = None,
) -> ToolChoice | None:
    """Return a narrow tool choice for turns that need deterministic grounding."""
    if force_tool_call:
        return "required"
    if force_live_context:
        for tool in tools or []:
            name = _tool_name(tool)
            if canonical_ha_tool_name(name) == LIVE_CONTEXT_TOOL_NAME:
                return {"type": "function", "function": {"name": name}}
    if (
        require_grounding
        and should_force_search_in_voice_path(user_text, route_decision)
        and _has_tool(tools, SEARCH_TOOL_NAME)
    ):
        return {"type": "function", "function": {"name": SEARCH_TOOL_NAME}}
    return None


def _has_tool(tools: list[dict[str, Any]] | None, tool_name: str) -> bool:
    for tool in tools or []:
        function = tool.get("function") or {}
        if function.get("name") == tool_name:
            return True
    return False


def _tool_name(tool: dict[str, Any]) -> str:
    function = tool.get("function") or {}
    return str(function.get("name") or "")


def _resolve_satellite_area_id(
    hass: HomeAssistant, user_input: conversation.ConversationInput
) -> str:
    """Resolve the originating voice satellite's Home Assistant area_id, if assigned."""
    try:
        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
    except Exception:  # noqa: BLE001
        return ""
    sat_id = str(getattr(user_input, "satellite_id", "") or "").strip()
    dev_id = str(getattr(user_input, "device_id", "") or "").strip()
    if sat_id:
        entry = ent_reg.async_get(sat_id)
        if entry is not None:
            if entry.area_id:
                return entry.area_id
            if entry.device_id and (dev := dev_reg.async_get(entry.device_id)) and dev.area_id:
                return dev.area_id
    if dev_id:
        if (dev := dev_reg.async_get(dev_id)) and dev.area_id:
            return dev.area_id
    return ""


_SESSION_MEMORY_PREFIX = "以下是助手可用的本地记忆。"
_MAX_DIALOGUE_FRAME_KEYS = 128
_DIALOGUE_FRAME_TTL_S = 1800.0


def _is_ha_home_tool_name(tool_name: str) -> bool:
    """Return whether a tool operates on Home Assistant home/device/room entities."""
    canonical = canonical_ha_tool_name(tool_name)
    return canonical.startswith("Hass") or canonical in {
        LIVE_CONTEXT_TOOL_NAME,
        ROOMMIND_STATUS_TOOL_NAME,
        ROOMMIND_CONTROL_TOOL_NAME,
    }


def _needs_ha_entity_inventory(
    effective_tools: list[dict[str, Any]] | None,
    route_decision: RouteDecision,
) -> bool:
    """Return whether the current LLM call needs HA's exposed entity inventory."""
    if effective_tools:
        return any(_is_ha_home_tool_name(_tool_name(tool)) for tool in effective_tools)
    return any(_is_ha_home_tool_name(name) for name in route_decision.allowed_tools)


def _trim_entity_inventory_prompt(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Strip HA's bulky exposed-entity dump when no HA home/device tool is exposed."""
    trimmed = False
    out: list[dict[str, Any]] = []
    markers = (
        "Static Context:",
        "Live Context:",
        "An overview of the areas and the devices in this smart home:",
    )
    for msg in messages:
        if msg.get("role") == "system" and isinstance(msg.get("content"), str):
            content = msg["content"]
            earliest = min((pos for m in markers if (pos := content.find(m)) != -1), default=-1)
            if earliest != -1:
                prefix = content[:earliest].rstrip()
                out.append({**msg, "content": prefix or "Reply naturally and concisely in plain text."})
                trimmed = True
                continue
        out.append(msg)
    return out, trimmed


def _filter_visible_tools(
    tools: list[dict[str, Any]] | None,
    route_decision: RouteDecision,
    user_text: str = "",
) -> list[dict[str, Any]] | None:
    """Expose only tools authorized by the canonical effective tool scope."""
    if tools is None:
        return None
    allowed = effective_allowed_tools(route_decision, user_text=user_text)
    if not allowed:
        return []
    return [
        tool for tool in tools if canonical_ha_tool_name(_tool_name(tool)) in allowed
    ]


def _is_live_context_task_type(task_type: str) -> bool:
    return task_type in {
        "weather_query",
        "home_state",
        "indoor_environment_query",
        "outdoor_current_weather_query",
        "home_temperature_summary",
    }


def _multi_intent_is_local(plan: MultiIntentPlan) -> bool:
    """Return whether all planned subtasks can complete without model execution."""
    if not plan.is_multi_intent:
        return False
    for subtask in plan.subtasks:
        decision = subtask.route_decision
        if decision.forecast_required or decision.requires_external_info:
            return False
        if decision.task_type in INVENTORY_TASK_TYPES:
            continue
        if decision.next_action == "call_tool_then_local_render":
            continue
        return False
    return True


def _compose_spoken_subanswers(subanswers: list[str]) -> str:
    """Compose local subtask answers into one concise spoken response."""
    parts = [part.strip() for part in subanswers if part and part.strip()]
    if not parts:
        return ""
    return " ".join(_ensure_sentence(part) for part in parts)


def _final_must_cover(plan: MultiIntentPlan) -> list[str]:
    """Return stable coverage keys for every subtask the composer must include."""
    return [
        f"{subtask.route_decision.task_type}:{subtask.index}"
        for subtask in plan.subtasks
    ]


def _ensure_sentence(text: str) -> str:
    value = str(text or "").strip()
    return value if value.endswith(("。", "！", "？", ".", "!", "?")) else f"{value}。"


def _chat_log_has_tool(chat_log: conversation.ChatLog, tool_name: str) -> bool:
    return _chat_log_tool_name(chat_log, tool_name) is not None


def _chat_log_tool_name(chat_log: conversation.ChatLog, tool_name: str) -> str | None:
    """Resolve a policy name to the exact name advertised by this API instance."""
    llm_api = getattr(chat_log, "llm_api", None)
    return next(
        (
            name
            for tool in getattr(llm_api, "tools", ()) or ()
            if canonical_ha_tool_name(name := getattr(tool, "name", "")) == tool_name
        ),
        None,
    )


def _resolution_frame_for_route(
    route_decision: RouteDecision,
) -> SemanticResolutionFrame | None:
    """Return the common resolution/commitment frame for routed capabilities."""
    if route_decision.task_type == "weather_forecast_query":
        return weather_resolution_frame(
            operation="forecast",
            location_hint=route_decision.location_hint,
            time_horizon=route_decision.time_horizon,
            missing_requirements=route_decision.missing_requirements,
        )
    entity_resolution = route_decision.metadata.get("entity_resolution")
    if isinstance(entity_resolution, dict):
        raw_entity = str(
            entity_resolution.get("raw_entity")
            or next(iter(route_decision.metadata.get("named_entities", ()) or ()), "")
        )
        return resolution_frame_from_entity_resolution(
            operation=str(route_decision.metadata.get("operation") or "answer_fact"),
            raw_entity=raw_entity,
            entity_resolution=entity_resolution,
            answerability=str(route_decision.metadata.get("answerability") or ""),
        )
    return None


def _local_live_context_tool_args(
    text: str, route_decision: RouteDecision | None = None
) -> dict[str, Any]:
    slots = _local_live_context_slots(text, route_decision)
    args: dict[str, Any] = {}
    domain = str(slots.get("domain") or "")
    area = str(slots.get("area") or "")
    if domain:
        args["domain"] = domain
    if area:
        args["area"] = area
    return _normalize_tool_args(LIVE_CONTEXT_TOOL_NAME, args, user_text=text)


def _local_live_context_slots(
    text: str, route_decision: RouteDecision | None = None
) -> dict[str, str]:
    normalized = _normalize_live_context_hint(text)
    metadata = route_decision.metadata if route_decision is not None else {}
    area = str(metadata.get("area") or _local_live_context_area(text))
    metric = _local_live_context_metric(normalized)
    device_hint = str(metadata.get("device_hint") or "")
    routed_domain = str(metadata.get("domain") or "")
    if routed_domain:
        domain = routed_domain
    elif route_decision is not None and route_decision.scope == "outdoor_weather":
        domain = "weather"
    elif "空调" in text:
        domain = "climate"
        device_hint = device_hint or "空调"
    else:
        domain = "sensor"
    return {
        "area": area,
        "metric": metric,
        "domain": domain,
        "device_hint": device_hint,
    }


def _local_live_context_area(text: str) -> str:
    for area in sorted(_HOME_AREA_HINTS, key=len, reverse=True):
        if area in text:
            return area
    return ""


def _local_live_context_metric(normalized: str) -> str:
    return environment_metric_from_text(normalized) or "state"


def _tool_call_fingerprint(tool_call: llm.ToolInput) -> tuple[str, str]:
    """Return a stable per-turn fingerprint for duplicate tool suppression."""
    if canonical_ha_tool_name(tool_call.tool_name) == LIVE_CONTEXT_TOOL_NAME:
        return (LIVE_CONTEXT_TOOL_NAME, "*")
    return (
        tool_call.tool_name,
        json.dumps(
            tool_call.tool_args,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ),
    )


def _duplicate_tool_reason(
    tool_call: llm.ToolInput,
    tool_counts: dict[tuple[str, str], int],
) -> str | None:
    """Return a trace reason if this tool call should be suppressed."""
    if _is_action_tool(tool_call.tool_name):
        return None
    if (
        tool_counts.get(_tool_call_fingerprint(tool_call), 0)
        < SAME_TOOL_SAME_ARGS_LIMIT
    ):
        return None
    if canonical_ha_tool_name(tool_call.tool_name) == LIVE_CONTEXT_TOOL_NAME:
        return "duplicate_live_context"
    if tool_call.tool_name == SEARCH_TOOL_NAME:
        return "duplicate_search"
    return "duplicate_tool"


def _record_tool_calls(
    tool_calls: list[llm.ToolInput],
    tool_counts: dict[tuple[str, str], int],
) -> None:
    """Record executed non-action tool calls for per-turn duplicate detection."""
    for tool_call in tool_calls:
        if _is_action_tool(tool_call.tool_name):
            continue
        fingerprint = _tool_call_fingerprint(tool_call)
        tool_counts[fingerprint] = tool_counts.get(fingerprint, 0) + 1


def _extra_body_from_options(options: dict[str, Any]) -> dict[str, Any] | None:
    """Parse optional OpenAI-compatible extra body JSON from options."""
    return parse_extra_body(options.get("extra_body"))


class LLMGatewayConversationEntity(
    conversation.ConversationEntity, conversation.AbstractConversationAgent
):
    """An OpenAI-compatible conversation agent."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: LLMGatewayConfigEntry) -> None:
        """Initialize the agent."""
        self.entry = entry
        self._dialogue_frames: dict[str, DialogueFrameStack] = {}
        self._dialogue_frames_updated_at: dict[str, float] = {}
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="LLM Gateway",
            model=legacy_model_from_options(entry.options),
            entry_type=dr.DeviceEntryType.SERVICE,
        )
        if entry.options.get(CONF_LLM_HASS_API):
            self._attr_supported_features = (
                conversation.ConversationEntityFeature.CONTROL
            )

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    async def async_added_to_hass(self) -> None:
        """Register as the conversation agent for this entry."""
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the conversation agent."""
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

    async def _speak(
        self,
        chat_log: conversation.ChatLog,
        text: str | None,
    ) -> None:
        """Append one assistant speech turn, draining any tool-result queue."""
        if not text:
            return
        async for _tool_result in chat_log.async_add_assistant_content(
            conversation.AssistantContent(agent_id=self.entity_id, content=text)
        ):
            pass

    def _registered_area_names(self) -> tuple[str, ...]:
        """Return configured HA area names without failing on minimal test doubles."""
        try:
            area_reg = ar.async_get(self.hass)
            areas = area_reg.async_list_areas()
        except (AttributeError, KeyError, RuntimeError, TypeError):
            return ()
        return tuple(
            stripped
            for area in areas
            if (stripped := str(getattr(area, "name", "") or "").strip())
        )

    def _turn_is_stale(
        self,
        runtime: LLMGatewayRuntimeData,
        run_id: str,
        turn_token: TurnToken,
        *,
        reason: str,
        **attrs: Any,  # noqa: ANN401 - trace attrs are pass-through metadata
    ) -> bool:
        """Mark a cancelled run when the token no longer owns the turn."""
        if runtime.turn_controller.is_current(turn_token):
            return False
        self._mark_run(
            runtime,
            run_id,
            "backend_tasks_cancelled",
            status="cancelled",
            attrs={
                "reason": reason,
                **runtime.turn_controller.stale_attrs(turn_token),
                **attrs,
            },
        )
        return True

    def _drop_dialogue_frame(self, pending_key: str) -> None:
        """Remove a pending dialogue frame entry and its timestamp."""
        self._dialogue_frames.pop(pending_key, None)
        self._dialogue_frames_updated_at.pop(pending_key, None)

    def _prune_dialogue_frames(self, now: float | None = None) -> None:
        """Evict empty, expired, or excess dialogue frame stacks."""
        current = time.monotonic() if now is None else now
        stale_keys = [
            key
            for key, stack in self._dialogue_frames.items()
            if stack.active_frame() is None
            or (
                key in self._dialogue_frames_updated_at
                and current - self._dialogue_frames_updated_at[key]
                > _DIALOGUE_FRAME_TTL_S
            )
        ]
        for key in stale_keys:
            self._drop_dialogue_frame(key)
        overflow = len(self._dialogue_frames) - _MAX_DIALOGUE_FRAME_KEYS
        if overflow > 0:
            oldest = sorted(
                self._dialogue_frames,
                key=lambda k: self._dialogue_frames_updated_at.get(k, 0.0),
            )[:overflow]
            for key in oldest:
                self._drop_dialogue_frame(key)

    async def _async_handle_message(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Process one user turn."""
        started = time.monotonic()
        # HA allocates the first conversation ID on the chat log, not the input.
        cleaned_text = strip_leading_wakeword(user_input.text)
        user_input = replace(
            user_input,
            conversation_id=chat_log.conversation_id,
            text=cleaned_text,
        )
        options = self.entry.options
        runtime = self.entry.runtime_data
        run_id = runtime.voice_runs.start(
            conversation_id=user_input.conversation_id,
            user_text=user_input.text,
        )
        turn_scope = (
            str(getattr(user_input, "satellite_id", "") or "").strip()
            or str(getattr(user_input, "device_id", "") or "").strip()
            or "default"
        )
        turn_start = runtime.turn_controller.start(run_id, scope=turn_scope)
        turn_token = turn_start.token
        self._mark_run(
            runtime,
            run_id,
            "turn_started",
            attrs=turn_start.as_dict(),
        )
        if turn_start.cancelled_turn_id:
            if callable(getattr(runtime.turn_controller, "async_dispose_turn", None)):
                await runtime.turn_controller.async_dispose_turn(turn_start.cancelled_turn_id)
            runtime.voice_runs.mark(
                turn_start.cancelled_turn_id,
                "turn_cancelled",
                status="cancelled",
                attrs={
                    "reason": turn_start.cancel_reason,
                    "superseded_by": run_id,
                    "generation": turn_token.generation,
                },
            )
            await self._async_request_local_barge_in(
                runtime,
                run_id,
                turn_start.cancelled_turn_id,
            )
        if getattr(user_input, "satellite_id", None) or getattr(user_input, "device_id", None):
            await self._async_mount_media_ducking(runtime, turn_token)
        self._mark_run(
            runtime,
            run_id,
            "speech_captured",
            attrs={"short_text": "已听到。"},
        )
        llm_data_loaded = False
        ephemeral_system_prompts: list[str] = []

        async def _ensure_llm_data() -> conversation.ConversationResult | None:
            nonlocal llm_data_loaded
            if llm_data_loaded:
                return None
            try:
                await chat_log.async_provide_llm_data(
                    user_input.as_llm_context(DOMAIN),
                    options.get(CONF_LLM_HASS_API),
                    options.get(CONF_PROMPT),
                    user_input.extra_system_prompt,
                )
            except conversation.ConverseError as err:
                self._mark_run(
                    runtime,
                    run_id,
                    "llm_data",
                    status="error",
                    attrs={"error": type(err).__name__},
                )
                runtime.voice_runs.finish(
                    run_id,
                    status="error",
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
                async_finish = getattr(runtime.turn_controller, "async_finish", None)
                if callable(async_finish):
                    await async_finish(turn_token)
                else:
                    runtime.turn_controller.finish(turn_token)
                return err.as_conversation_result()
            llm_data_loaded = True
            self._mark_run(runtime, run_id, "llm_data")
            return None

        self._prune_dialogue_frames()
        pending_key = dialogue_pending_key(
            user_input.conversation_id,
            getattr(user_input, "device_id", "") or "",
            self.entry.entry_id,
        )
        existing_stack = self._dialogue_frames.get(pending_key)
        if (
            existing_stack is not None
            and existing_stack.active_frame() is not None
            and is_followup_filler_noise(user_input.text)
        ):
            self._drop_dialogue_frame(pending_key)
            self._mark_run(
                runtime,
                run_id,
                "followup_noise_ignored",
                attrs={"interaction_state": "idle"},
            )
            await self._speak(chat_log, "好的。")
            return await self._async_finalize_turn(
                user_input,
                chat_log,
                started,
                {"kind": "local_dialogue_control", "model": "followup_noise_filter"},
                run_id,
                turn_token,
            )
        frame_stack = (
            existing_stack if existing_stack is not None else DialogueFrameStack()
        )
        dialogue_transaction = resolve_dialogue_transaction(
            user_input.text,
            frame_stack,
        )
        if frame_stack.active_frame() is not None:
            self._dialogue_frames[pending_key] = frame_stack
            self._dialogue_frames_updated_at[pending_key] = time.monotonic()
        elif existing_stack is not None:
            self._drop_dialogue_frame(pending_key)
        for transition in dialogue_transaction.transitions:
            self._mark_run(
                runtime,
                run_id,
                f"dialogue/frame_{transition.kind}",
                attrs=transition.as_dict(),
            )
        effective_text = dialogue_transaction.effective_text or user_input.text
        if dialogue_transaction.relation == "new_task":
            previous_texts = [
                item.content
                for item in chat_log.content
                if isinstance(item, conversation.UserContent)
            ][:-1]
            effective_text = resolve_room_query_followup(
                effective_text,
                previous_texts,
                area_names=tuple(
                    name
                    for area in ar.async_get(self.hass).async_list_areas()
                    for name in (area.name, *area.aliases)
                ),
            )
        effective_text = _fix_homophone_device_aliases(self.hass, effective_text)
        if (
            dialogue_transaction.relation != "new_task"
            or dialogue_transaction.suspended_frame is not None
        ):
            self._mark_run(
                runtime,
                run_id,
                "pending_state_resolver",
                attrs={
                    **dialogue_transaction.as_dict(),
                    "dialogue_frame_stack": frame_stack.as_dict(),
                },
            )
        if dialogue_transaction.relation == "new_task" and (
            dialogue_transaction.suspended_frame is not None
        ):
            self._drop_dialogue_frame(pending_key)
        if dialogue_transaction.relation == "cancellation":
            self._drop_dialogue_frame(pending_key)
            self._mark_run(
                runtime,
                run_id,
                "cancel",
                attrs={
                    "interaction_state": "cancelled",
                    "prompt": dialogue_transaction.prompt or "好的，已取消。",
                },
            )
            await self._speak(chat_log, dialogue_transaction.prompt or "好的，已取消。")

            return await self._async_finalize_turn(
                user_input,
                chat_log,
                started,
                {"kind": "local_dialogue_control", "model": "pending_state_resolver"},
                run_id,
                turn_token,
            )
        if dialogue_transaction.relation in {"permission", "confirmation"}:
            prompt = dialogue_transaction.prompt or "你想查哪个地方？"
            self._mark_run(
                runtime,
                run_id,
                "local_route_clarify",
                attrs={
                    "interaction_state": "awaiting_user_info",
                    "prompt": prompt,
                    "dialogue_relation": dialogue_transaction.relation,
                    "dialogue_transaction": dialogue_transaction.as_dict(),
                    "dialogue_frame_stack": frame_stack.as_dict(),
                    "llm_used": False,
                    "tools_used": [],
                    "tools_used_count": 0,
                },
            )
            await self._speak(chat_log, prompt)

            return await self._async_finalize_turn(
                user_input,
                chat_log,
                started,
                {"kind": "local_dialogue_followup", "model": "pending_state_resolver"},
                run_id,
                turn_token,
            )
        if dialogue_transaction.relation == "slot_fill":
            if frame_stack.active_frame() is None:
                self._drop_dialogue_frame(pending_key)
            ephemeral_system_prompts.append(
                f"Resolved follow-up request: {effective_text}"
            )

        route_decision = _apply_search_offer_followup(
            effective_text,
            chat_log,
            decide_route(effective_text),
        )
        self._mark_run(
            runtime,
            run_id,
            "route_decision",
            attrs={
                **route_decision.as_dict(),
                "effective_text": effective_text,
                "dialogue_relation": dialogue_transaction.relation,
            },
        )
        if resolution_frame := _resolution_frame_for_route(route_decision):
            self._mark_run(
                runtime,
                run_id,
                "resolution_kernel",
                attrs=resolution_frame.as_dict(),
            )

        if dialogue_transaction.relation == "unresolved":
            if dialogue_transaction.expired:
                if frame_stack.active_frame() is None:
                    self._drop_dialogue_frame(pending_key)
            elif route_decision.task_family == "unknown_or_ambiguous":
                prompt = dialogue_transaction.prompt or "还需要补充信息。"
                self._mark_run(
                    runtime,
                    run_id,
                    "local_route_clarify",
                    attrs={
                        "llm_used": False,
                        "tools_used": [],
                        "tools_used_count": 0,
                        **route_decision.as_dict(),
                        "dialogue_transaction": dialogue_transaction.as_dict(),
                        "dialogue_frame_stack": frame_stack.as_dict(),
                        "interaction_state": "awaiting_user_info",
                        "prompt": prompt,
                    },
                )
                await self._speak(chat_log, prompt)

                return await self._async_finalize_turn(
                    user_input,
                    chat_log,
                    started,
                    {
                        "kind": "local_dialogue_followup",
                        "model": "pending_state_resolver",
                        "max_tokens": 0,
                        "timeout_s": 0,
                        "async_deep_task": False,
                        "route_decision": route_decision.as_dict(),
                    },
                    run_id,
                    turn_token,
                )
            else:
                self._drop_dialogue_frame(pending_key)

        first_response = decide_first_response(effective_text, route_decision)
        self._mark_run(
            runtime,
            run_id,
            "first_response",
            attrs=first_response.as_dict(),
        )
        tz_name = str(
            getattr(getattr(self.hass, "config", None), "time_zone", None)
            or "Asia/Shanghai"
        )
        try:
            tz_info = ZoneInfo(tz_name)
        except Exception:  # noqa: BLE001
            tz_info = ZoneInfo("Asia/Shanghai")
        now_dt = datetime.now(tz=UTC).astimezone(tz_info)
        time_state = getattr(runtime, "time_context_state", None)
        if not isinstance(time_state, dict):
            time_state = {}
            if hasattr(runtime, "time_context_state"):
                runtime.time_context_state = time_state
        sess_key = chat_log.conversation_id or "__default__"
        time_bucket = time_state.setdefault(sess_key, {})
        raw_prev_dt = time_bucket.get("last_user_turn_dt")
        prev_turn_dt = raw_prev_dt if isinstance(raw_prev_dt, datetime) else None
        if prev_turn_dt is not None:
            time_bucket["prev_user_turn_iso"] = prev_turn_dt.isoformat(
                timespec="seconds"
            )
        time_bucket["last_user_turn_dt"] = now_dt
        if any(
            k in effective_text
            for k in (
                "时间",
                "几点",
                "刚才",
                "上次",
                "上一个",
                "今天",
                "明天",
                "农历",
                "节气",
                "季节",
            )
        ):
            time_bucket["force_refresh_next"] = True

        local_cal_reply = try_answer_local_time_calendar(
            effective_text,
            now_dt,
            prev_turn_dt=prev_turn_dt,
        )
        if local_cal_reply is not None:
            self._mark_run(runtime, run_id, "local_time_calendar")
            await self._speak(chat_log, local_cal_reply)
            return await self._async_finalize_turn(
                user_input,
                chat_log,
                started,
                {
                    "kind": "local_time_calendar",
                    "model": "calendar_tools",
                    "max_tokens": 0,
                    "timeout_s": 0,
                    "async_deep_task": False,
                    "route_decision": route_decision.as_dict(),
                },
                run_id,
                turn_token,
            )

        multi_intent_plan = plan_multi_intent(effective_text)
        if multi_intent_plan.is_multi_intent and not _should_bypass_multi_intent(
            multi_intent_plan
        ):
            if _multi_intent_is_local(multi_intent_plan):
                if (err_result := await _ensure_llm_data()) is not None:
                    return err_result
            return await self._async_handle_multi_intent(
                user_input,
                chat_log,
                started,
                first_response,
                route_decision,
                multi_intent_plan,
                run_id,
                turn_token,
            )

        local_control_speech = await async_handle_voice_runtime_command(
            self.hass, effective_text
        )
        if local_control_speech is not None:
            self._mark_run(runtime, run_id, "local_control")
            await self._speak(chat_log, local_control_speech)

            return await self._async_finalize_turn(
                user_input,
                chat_log,
                started,
                {
                    "kind": "local_control",
                    "model": "voice_runtime_control",
                    "max_tokens": 0,
                    "timeout_s": 0,
                    "async_deep_task": False,
                    "route_decision": route_decision.as_dict(),
                },
                run_id,
                turn_token,
            )
        if (
            route_decision.task_type == "weather_forecast_query"
            and route_decision.next_action == "clarify"
            and not route_decision.location_hint
        ):
            weather_ctx = await WeatherContextProvider(self.hass).async_get_forecast(
                location_hint="",
                forecast_type="daily",
            )
            if weather_ctx is not None and weather_ctx.forecasts.daily:
                if not has_weather_advice_intent(effective_text):
                    self._mark_run(
                        runtime,
                        run_id,
                        "weather_entity",
                        attrs={
                            **weather_ctx.trace_attrs(),
                            "task_type": route_decision.task_type,
                            "time_horizon": route_decision.time_horizon,
                            "forecast_required": True,
                            "llm_used": False,
                            "home_default_location": True,
                        },
                    )
                    await self._speak(
                        chat_log,
                        render_weather_context_answer(
                            weather_ctx,
                            time_horizon=route_decision.time_horizon or "tomorrow",
                            requested_metric=environment_metric_from_text(
                                effective_text
                            ),
                            language=detect_utterance_language(effective_text),
                        ),
                    )
                    return await self._async_finalize_turn(
                        user_input,
                        chat_log,
                        started,
                        _local_route_trace(
                            "local_weather",
                            "weather_context_provider",
                            first_response,
                            route_decision,
                        ),
                        run_id,
                        turn_token,
                    )
                turn_lang = detect_utterance_language(effective_text)
                forecast_snippet = format_forecast_for_llm(
                    weather_ctx,
                    time_horizon=route_decision.time_horizon or "tomorrow",
                    language=turn_lang,
                )
                if forecast_snippet:
                    lang_rule = (
                        " Respond strictly in English."
                        if turn_lang == "en"
                        else ""
                    )
                    ephemeral_system_prompts.append(
                        "Local weather forecast context (use this factual data directly "
                        f"for the user's home location without asking for location): {forecast_snippet}."
                        f"{lang_rule}"
                    )
                    route_decision = replace(
                        route_decision,
                        next_action="answer_with_llm",
                        route="fast",
                        requires_llm=True,
                        missing_requirements=(),
                        allowed_tools=(),
                        metadata={
                            **route_decision.metadata,
                            "local_forecast_context": forecast_snippet,
                            "answerability": "answerable",
                        },
                    )

        loop_context = TurnLoopContext(
            text=effective_text,
            route_decision=route_decision,
            turn_id=run_id,
            default_area_id=_resolve_satellite_area_id(self.hass, user_input),
        )
        selected_loop = select_turn_loop(
            (
                DeterministicCapabilityLoop(),
                ClarificationDialogueLoop(),
                LocalLiveContextLoop(),
            ),
            loop_context,
        )
        if selected_loop is not None:
            if selected_loop.name == "local_live_context":
                if (err_result := await _ensure_llm_data()) is not None:
                    return err_result
            self._mark_run(
                runtime,
                run_id,
                "loop_selected",
                attrs={"loop": selected_loop.name},
            )
            loop_result = await run_turn_loop(
                selected_loop,
                self.hass,
                loop_context,
                self._live_context_services(chat_log),
            )
            if loop_result is None:
                self._mark_run(
                    runtime,
                    run_id,
                    "local_capability_execute",
                    status="error",
                    attrs={
                        **route_decision.as_dict(),
                        "reason": "executor_not_applicable",
                        "llm_used": False,
                    },
                )
                await self._speak(chat_log, "这个操作我还不能本地执行，请换个说法。")

                return await self._async_finalize_turn(
                    user_input,
                    chat_log,
                    started,
                    _local_route_trace(
                        "local_action",
                        "capability_executor",
                        first_response,
                        route_decision,
                    ),
                    run_id,
                    turn_token,
                )

            frame = loop_result.dialogue_frame
            if frame is not None:
                stack = self._dialogue_frames.setdefault(
                    pending_key,
                    DialogueFrameStack(),
                )
                self._dialogue_frames_updated_at[pending_key] = time.monotonic()
                transitions = stack.push(frame)
                self._prune_dialogue_frames()
                for transition in transitions:
                    self._mark_run(
                        runtime,
                        run_id,
                        f"dialogue/frame_{transition.kind}",
                        attrs=transition.as_dict(),
                    )
            for event in loop_result.trace_events:
                attrs = dict(event.attrs)
                if event.stage == "local_route_clarify":
                    attrs.update(
                        {
                            "dialogue_frame": frame.as_dict() if frame else {},
                            "dialogue_frame_stack": (
                                self._dialogue_frames[pending_key].as_dict()
                                if frame is not None
                                and pending_key in self._dialogue_frames
                                else {}
                            ),
                        }
                    )
                self._mark_run(
                    runtime,
                    run_id,
                    event.stage,
                    status=event.status,
                    attrs=attrs,
                )
                if event.stage == "local_capability_execute":
                    act_trace = attrs.get("action_trace") or {}
                    scope = str(act_trace.get("control_scope") or "")
                    if scope.startswith(("room", "hvac_silent")):
                        LOGGER.info(
                            "RoomMind voice action run_id=%s scope=%s status=%s area=%s",
                            run_id,
                            scope,
                            attrs.get("status"),
                            act_trace.get("area_id") or act_trace.get("paused_room") or "",
                        )
            answer_confidence = (
                evaluate_local_answer_confidence(route_decision, loop_result)
                if selected_loop.name == "local_live_context"
                else None
            )
            if (
                answer_confidence is not None
                and answer_confidence.should_escalate_to_llm
            ):
                self._mark_run(
                    runtime,
                    run_id,
                    "local_to_llm_escalation",
                    attrs={
                        "loop": selected_loop.name,
                        "stop_reason": loop_result.stop_reason,
                        "answer_confidence": answer_confidence.as_dict(),
                    },
                )
                route_decision = replace(
                    route_decision,
                    requires_llm=True,
                    next_action="answer_with_llm",
                    route="fast",
                    confidence=answer_confidence.score,
                    metadata={
                        **route_decision.metadata,
                        "escalated_from": selected_loop.name,
                        "answer_confidence": answer_confidence.as_dict(),
                    },
                )
            else:
                verdict = dict(loop_result.outcome_verdict)
                if answer_confidence is not None:
                    verdict["answer_confidence"] = answer_confidence.as_dict()
                loop_completed_attrs: dict[str, Any] = {
                    "loop": selected_loop.name,
                    "outcome": loop_result.status,
                    "step_count": loop_result.step_count,
                    "stop_reason": loop_result.stop_reason,
                    "continuation_reasons": list(loop_result.continuation_reasons),
                    "outcome_verdict": verdict,
                    "terminal_outcome": loop_result.status,
                    "total_duration_ms": loop_result.total_duration_ms,
                    "final_phase": loop_result.final_phase,
                }
                if answer_confidence is not None:
                    loop_completed_attrs["answer_confidence"] = (
                        answer_confidence.as_dict()
                    )
                self._mark_run(
                    runtime,
                    run_id,
                    "loop_completed",
                    attrs=loop_completed_attrs,
                )
                cleared_history = any(
                    (ev.attrs.get("action_trace") or {}).get("control_scope")
                    == "privacy_clear_history"
                    for ev in loop_result.trace_events
                )
                if cleared_history:
                    self._dialogue_frames.clear()
                    self._dialogue_frames_updated_at.clear()
                    chat_log.content[:] = [
                        c
                        for c in chat_log.content[:1]
                        if isinstance(c, conversation.SystemContent)
                    ]
                await self._speak(chat_log, loop_result.speech)

                route_trace = _local_route_trace(
                    loop_result.route_kind,
                    loop_result.route_model,
                    first_response,
                    route_decision,
                )
                if cleared_history:
                    route_trace["skip_memory_record"] = True
                route_trace["harness_loop"] = {
                    "name": selected_loop.name,
                    "step_count": loop_result.step_count,
                    "stop_reason": loop_result.stop_reason,
                    "continuation_reasons": list(loop_result.continuation_reasons),
                    "outcome_verdict": verdict,
                    "terminal_outcome": loop_result.status,
                    "total_duration_ms": loop_result.total_duration_ms,
                    "final_phase": loop_result.final_phase,
                }
                route_trace["terminal_outcome"] = loop_result.status
                route_trace["outcome_verdict"] = verdict

                return await self._async_finalize_turn(
                    user_input,
                    chat_log,
                    started,
                    route_trace,
                    run_id,
                    turn_token,
                )
        if route_decision.route == "local_capability_overview":
            return await self._async_render_capability_overview(
                runtime,
                chat_log,
                user_input,
                started,
                first_response,
                route_decision,
                run_id,
                turn_token,
            )
        if first_response.task_type in INVENTORY_TASK_TYPES:
            if (err_result := await _ensure_llm_data()) is not None:
                return err_result
            inventory = render_device_inventory(
                effective_text,
                chat_log.content,
                known_areas=self._registered_area_names(),
            )
            if inventory:
                self._mark_run(
                    runtime,
                    run_id,
                    "local_inventory_render",
                    attrs=inventory.trace_attrs(),
                )
                await self._speak(chat_log, inventory.speech)

                return await self._async_finalize_turn(
                    user_input,
                    chat_log,
                    started,
                    {
                        "kind": "local_static_context",
                        "model": "device_inventory_renderer",
                        "max_tokens": 0,
                        "timeout_s": 0,
                        "async_deep_task": False,
                        "first_response": first_response.as_dict(),
                        "route_decision": route_decision.as_dict(),
                    },
                    run_id,
                    turn_token,
                )
        if local_answer := stable_fact_answer(effective_text):
            self._mark_run(
                runtime,
                run_id,
                "local_stable_answer",
                attrs={"source": "local_knowledge_cache"},
            )
            await self._speak(chat_log, local_answer)

            return await self._async_finalize_turn(
                user_input,
                chat_log,
                started,
                {
                    "kind": "local_stable_fact",
                    "model": "local_knowledge_cache",
                    "max_tokens": 0,
                    "timeout_s": 0,
                    "async_deep_task": False,
                    "first_response": first_response.as_dict(),
                    "route_decision": route_decision.as_dict(),
                },
                run_id,
                turn_token,
            )

        if (
            route_decision.task_type
            in {
                "outdoor_current_weather_query",
                "weather_forecast_query",
            }
            and route_decision.next_action != "clarify"
            and not route_decision.metadata.get("local_forecast_context")
            and not has_weather_advice_intent(effective_text)
        ):
            weather_result = await self._async_try_weather_context(
                user_input,
                chat_log,
                started,
                first_response,
                route_decision,
                run_id,
                turn_token,
                effective_text=effective_text,
            )
            if weather_result is not None:
                return weather_result

        if (err_result := await _ensure_llm_data()) is not None:
            return err_result
        route = select_model_route(effective_text, options, route_decision)
        self._mark_run(
            runtime,
            run_id,
            "route_selected",
            attrs={
                "route": route.kind,
                "model": route.model,
                "timeout_s": route.timeout_s,
            },
        )
        await self._async_compose_turn_context(
            chat_log,
            runtime,
            TurnContextRequest(
                conversation_id=user_input.conversation_id,
                route_kind=route.kind,
                task_type=route_decision.task_type,
                area_id=str(
                    route_decision.metadata.get("area")
                    or _resolve_satellite_area_id(self.hass, user_input)
                    or ""
                ),
            ),
            run_id,
        )

        if route.async_deep_task:
            messages, _elided = bound_model_messages(
                content_to_messages(chat_log.content),
                strip_prior_tool_turns=True,
                drop_error_speeches=(GATEWAY_ERROR_SPEECH,),
            )
            if ephemeral_system_prompts:
                messages = [
                    *messages,
                    *(
                        {"role": "system", "content": note}
                        for note in ephemeral_system_prompts
                    ),
                ]
            task_id = runtime.deep_tasks.submit(
                route=route,
                messages=messages,
                user_text=effective_text,
                temperature=options.get(CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE),
                top_p=options.get(CONF_TOP_P, RECOMMENDED_TOP_P),
            )
            LOGGER.info(
                "Submitted deep task task_id=%s model=%s messages=%d",
                task_id,
                route.model,
                len(messages),
            )
            self._mark_run(
                runtime,
                run_id,
                "deep_task_submitted",
                attrs={"task_id": task_id, "model": route.model},
            )
            provider_runs: list[dict[str, Any]] = [
                {
                    "iteration": 0,
                    "provider": {
                        "name": "background",
                        "model": route.model,
                        "fallback_used": False,
                        "fallback_reason": "",
                    },
                    "attempts": [],
                    "task_id": task_id,
                }
            ]
            await self._speak(chat_log, DEEP_TASK_ACK_SPEECH)

        else:
            provider_runs = await self._async_run_chat_log(
                chat_log,
                route,
                effective_text,
                run_id,
                first_response,
                turn_token,
                route_decision,
                ephemeral_system_prompts=tuple(ephemeral_system_prompts),
            )

        return await self._async_finalize_turn(
            user_input,
            chat_log,
            started,
            _route_trace(route, provider_runs, route_decision),
            run_id,
            turn_token,
            first_response,
            route_decision,
        )

    def _live_context_services(
        self, chat_log: conversation.ChatLog
    ) -> TurnLoopServices:
        """Share source selection between individual and composed room queries."""
        return TurnLoopServices(
            plan_live_context=lambda text, decision: (
                _local_live_context_tool_args(text, decision),
                _local_live_context_slots(text, decision),
            ),
            execute_live_context=lambda args: self._async_execute_live_context_tool(
                chat_log, args
            ),
            read_area_observation=(
                lambda text, decision: read_area_observation(self.hass, text, decision)
            )
            if _chat_log_has_tool(chat_log, LIVE_CONTEXT_TOOL_NAME)
            else None,
        )

    async def _async_execute_live_context_tool(
        self,
        chat_log: conversation.ChatLog,
        tool_args: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute one Harness-owned live-context step through the HA tool seam."""
        tool_name = _chat_log_tool_name(chat_log, LIVE_CONTEXT_TOOL_NAME)
        if tool_name is None:
            return {
                "error": "missing_GetLiveContext_tool",
                "code": "tool_unavailable",
                "retryable": False,
            }
        tool_call = llm.ToolInput(
            id=ulid.ulid_now(),
            tool_name=tool_name,
            tool_args=tool_args,
        )
        try:
            async for tool_result in chat_log.async_add_assistant_content(
                conversation.AssistantContent(
                    agent_id=self.entity_id,
                    content=None,
                    tool_calls=[tool_call],
                )
            ):
                result = tool_result.result.data
                return (
                    dict(result)
                    if isinstance(result, dict)
                    else {
                        "error": "invalid_GetLiveContext_result",
                        "code": "invalid_tool_result",
                        "retryable": False,
                    }
                )
        except TimeoutError:
            return {
                "error": "GetLiveContext_timeout",
                "code": "timeout",
                "retryable": True,
            }
        except (HomeAssistantError, ValueError) as err:
            return {
                "error": type(err).__name__,
                "code": "tool_execution_error",
                "retryable": False,
            }
        return {
            "error": "missing_GetLiveContext_result",
            "code": "missing_tool_result",
            "retryable": False,
        }

    async def _async_try_weather_context(  # noqa: PLR0913, PLR0917
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        started: float,
        first_response: FirstResponseDecision,
        route_decision: RouteDecision,
        run_id: str,
        turn_token: TurnToken,
        *,
        effective_text: str | None = None,
    ) -> conversation.ConversationResult | None:
        """Answer weather turns from HA weather entities before sensor fallback."""
        runtime = self.entry.runtime_data
        provider = WeatherContextProvider(self.hass)
        if route_decision.task_type == "weather_forecast_query":
            context = await provider.async_get_forecast(
                location_hint=route_decision.location_hint,
                forecast_type="daily",
            )
            if context is None or not context.forecasts.daily:
                self._mark_run(
                    runtime,
                    run_id,
                    "weather_entity_unavailable",
                    status="error",
                    attrs={
                        "reason": "forecast_unavailable",
                        "task_type": route_decision.task_type,
                        "location_hint": route_decision.location_hint,
                    },
                )
                return None
        else:
            context = await provider.async_get_current(
                location_hint=route_decision.location_hint,
            )
            if context is None:
                self._mark_run(
                    runtime,
                    run_id,
                    "weather_entity_unavailable",
                    status="error",
                    attrs={
                        "reason": "weather_entity_unavailable",
                        "task_type": route_decision.task_type,
                        "location_hint": route_decision.location_hint,
                    },
                )
                return None

        query_text = effective_text or user_input.text
        speech = render_weather_context_answer(
            context,
            time_horizon=route_decision.time_horizon or "now",
            requested_metric=environment_metric_from_text(query_text),
            language=detect_utterance_language(query_text),
        )
        self._mark_run(
            runtime,
            run_id,
            "weather_entity",
            attrs={
                **context.trace_attrs(),
                "task_type": route_decision.task_type,
                "time_horizon": route_decision.time_horizon,
                "forecast_required": route_decision.forecast_required,
                "llm_used": False,
                "tools_used": [],
            },
        )
        await self._speak(chat_log, speech)

        return await self._async_finalize_turn(
            user_input,
            chat_log,
            started,
            _local_route_trace(
                "local_weather",
                "weather_context_provider",
                first_response,
                route_decision,
            ),
            run_id,
            turn_token,
        )

    async def _async_render_capability_overview(
        self,
        runtime: LLMGatewayRuntimeData,
        chat_log: conversation.ChatLog,
        user_input: conversation.ConversationInput,
        started: float,
        first_response: FirstResponseDecision,
        route_decision: RouteDecision,
        run_id: str,
        turn_token: TurnToken,
    ) -> conversation.ConversationResult:
        """Return a concise summary of active tools & household abilities plus a GenUI card."""
        enabled_tools = enabled_external_tools(self.entry.options, hass=self.hass)
        active_plugins = [
            tool.plugin
            for tool in enabled_tools
            if getattr(tool, "plugin", None) is not None
        ]
        plugin_items: dict[str, tuple[str, str]] = {}
        for plugin in active_plugins:
            grp = plugin.capability_group or plugin.name
            if grp not in plugin_items and plugin.capability_label and plugin.capability_summary:
                plugin_items[grp] = (plugin.capability_label, plugin.capability_summary)

        normalized_q = _fix_homophone_device_aliases(self.hass, user_input.text)
        scoped_group = ""
        if any(w in normalized_q for w in ("待办", "购物", "清单", "任务")):
            scoped_group = "todo"
        elif any(w in normalized_q for w in ("计时器", "倒计时")):
            scoped_group = "timer"
        elif "模式" in normalized_q:
            scoped_group = "household_mode"
        elif any(w in normalized_q for w in ("广播", "传话", "喊话")):
            scoped_group = "intercom"

        summary_items: list[tuple[str, str]] = [
            ("家居控制与温控", "开关灯光、空调、风扇、电热毯与 RoomMind 自动温控"),
            *plugin_items.values(),
        ]
        if any(t.name == "search_web" for t in enabled_tools):
            summary_items.append(("联网搜索", "查询实时新闻、百科资料与天气预报"))
        summary_items.append(("桌面卡片", "在屏幕推送清单、计时器或状态卡片"))

        if scoped_group and scoped_group in plugin_items:
            lbl, desc = plugin_items[scoped_group]
            speech = f"对{lbl}，我可以帮你{desc}。"
            card_items = [(lbl, desc)]
        elif scoped_group == "todo":
            speech = "当前尚未检测到本地待办列表实体或待办服务，暂无法操作待办清单。"
            card_items = summary_items
        else:
            managed_labels = "、".join(label for label, _ in summary_items[1:-1])
            speech = (
                f"我可以控制全屋家居设备与 RoomMind 温控，还能帮你管理{managed_labels}，并推送桌面卡片。"
                if managed_labels
                else "我可以控制全屋家居设备与 RoomMind 温控，并推送桌面卡片。"
            )
            card_items = summary_items

        await async_publish_ui_card(
            self.hass,
            {
                "title": "当前可用能力" if not scoped_group else card_items[0][0],
                "subtitle": f"共 {len(card_items)} 类工具已激活",
                "ttl_s": 35,
                "blocks": [
                    {
                        "type": "keyvalue",
                        "pairs": [{"key": k, "value": v} for k, v in card_items],
                    }
                ],
                "actions": [
                    {
                        "label": "看购物清单",
                        "action": {"kind": "prompt", "text": "购物清单上有什么？"},
                    },
                    {
                        "label": "看待办事项",
                        "action": {"kind": "prompt", "text": "待办清单上有什么？"},
                    },
                ],
            },
        )
        self._mark_run(
            runtime,
            run_id,
            "local_capability_overview",
            attrs={"capability_count": len(summary_items), "llm_used": False},
        )
        await self._speak(chat_log, speech)
        return await self._async_finalize_turn(
            user_input,
            chat_log,
            started,
            _local_route_trace(
                "local_capability_overview",
                "capability_overview_renderer",
                first_response,
                route_decision,
            ),
            run_id,
            turn_token,
        )

    async def _async_handle_multi_intent(  # noqa: PLR0911, PLR0913, PLR0917
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        started: float,
        first_response: FirstResponseDecision,
        route_decision: RouteDecision,
        multi_intent_plan: MultiIntentPlan,
        run_id: str,
        turn_token: TurnToken,
    ) -> conversation.ConversationResult:
        """Complete every supported local subtask or request separate turns."""
        runtime = self.entry.runtime_data
        self._mark_run(
            runtime,
            run_id,
            "multi_intent_plan",
            attrs=multi_intent_plan.as_dict(),
        )
        if not _multi_intent_is_local(multi_intent_plan):
            return await self._async_clarify_multi_intent(
                user_input,
                chat_log,
                started,
                first_response,
                route_decision,
                multi_intent_plan,
                run_id,
                turn_token,
                reason="requires_separate_turns",
                completed_subtasks=0,
            )
        if any(
            subtask.route_decision.next_action == "call_tool_then_local_render"
            for subtask in multi_intent_plan.subtasks
        ) and not _chat_log_has_tool(chat_log, LIVE_CONTEXT_TOOL_NAME):
            return await self._async_clarify_multi_intent(
                user_input,
                chat_log,
                started,
                first_response,
                route_decision,
                multi_intent_plan,
                run_id,
                turn_token,
                reason="live_context_required",
                completed_subtasks=0,
            )
        final_must_cover = _final_must_cover(multi_intent_plan)
        subanswers: list[str] = []
        subtask_traces: list[dict[str, Any]] = []
        for subtask in multi_intent_plan.subtasks:
            decision = subtask.route_decision
            if decision.task_type in INVENTORY_TASK_TYPES:
                inventory = render_device_inventory(
                    subtask.text,
                    chat_log.content,
                    known_areas=self._registered_area_names(),
                )
                if inventory is None:
                    return await self._async_clarify_multi_intent(
                        user_input,
                        chat_log,
                        started,
                        first_response,
                        route_decision,
                        multi_intent_plan,
                        run_id,
                        turn_token,
                        reason="inventory_context_required",
                        completed_subtasks=len(subtask_traces),
                    )
                self._mark_run(
                    runtime,
                    run_id,
                    "local_inventory_render",
                    attrs={
                        **inventory.trace_attrs(),
                        "subtask_index": subtask.index,
                        "subtask_text": subtask.text,
                    },
                )
                subanswers.append(inventory.speech)
                subtask_traces.append(subtask.as_dict())
                continue

            if decision.next_action != "call_tool_then_local_render":
                return await self._async_clarify_multi_intent(
                    user_input,
                    chat_log,
                    started,
                    first_response,
                    route_decision,
                    multi_intent_plan,
                    run_id,
                    turn_token,
                    reason="requires_separate_turns",
                    completed_subtasks=len(subtask_traces),
                )
            child = await run_turn_loop(
                LocalLiveContextLoop(),
                self.hass,
                TurnLoopContext(
                    text=subtask.text,
                    route_decision=decision,
                    turn_id=f"{run_id}:{subtask.index}",
                ),
                self._live_context_services(chat_log),
            )
            if child is not None:
                for event in child.trace_events:
                    self._mark_run(
                        runtime,
                        run_id,
                        event.stage,
                        status=event.status,
                        attrs={**event.attrs, "subtask_index": subtask.index},
                    )
            if child is None or child.outcome_verdict.get("answerable") is not True:
                return await self._async_clarify_multi_intent(
                    user_input,
                    chat_log,
                    started,
                    first_response,
                    route_decision,
                    multi_intent_plan,
                    run_id,
                    turn_token,
                    reason="target_evidence_required",
                    completed_subtasks=len(subtask_traces),
                )
            subanswers.append(child.speech)
            subtask_traces.append(
                {**subtask.as_dict(), "outcome_verdict": child.outcome_verdict}
            )

        speech = _compose_spoken_subanswers(subanswers)
        if not speech:
            return await self._async_clarify_multi_intent(
                user_input,
                chat_log,
                started,
                first_response,
                route_decision,
                multi_intent_plan,
                run_id,
                turn_token,
                reason="spoken_answer_required",
                completed_subtasks=len(subtask_traces),
            )
        self._mark_run(
            runtime,
            run_id,
            "spoken_answer_composer",
            attrs={
                "subanswer_count": len(subanswers),
                "llm_final_used": False,
                "subtasks": subtask_traces,
                "final_must_cover": final_must_cover,
            },
        )
        await self._speak(chat_log, speech)

        return await self._async_finalize_turn(
            user_input,
            chat_log,
            started,
            {
                "kind": "local_multi_intent",
                "model": "spoken_answer_composer",
                "max_tokens": 0,
                "timeout_s": 0,
                "async_deep_task": False,
                "first_response": first_response.as_dict(),
                "route_decision": {
                    **route_decision.as_dict(),
                    "metadata": {
                        **dict(route_decision.metadata),
                        "multi_intent": True,
                        "subtasks": subtask_traces,
                        "final_must_cover": final_must_cover,
                    },
                },
            },
            run_id,
            turn_token,
        )

    async def _async_clarify_multi_intent(  # noqa: PLR0913, PLR0917
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        started: float,
        first_response: FirstResponseDecision,
        route_decision: RouteDecision,
        multi_intent_plan: MultiIntentPlan,
        run_id: str,
        turn_token: TurnToken,
        *,
        reason: str,
        completed_subtasks: int,
    ) -> conversation.ConversationResult:
        """Request separate turns with exact completion evidence."""
        self._mark_run(
            self.entry.runtime_data,
            run_id,
            "multi_intent_split_required",
            status="warning",
            attrs={
                **multi_intent_plan.as_dict(),
                "reason": reason,
                "completed_subtasks": completed_subtasks,
            },
        )
        await self._speak(
            chat_log,
            "这个请求包含多个任务，请分开说，我会逐项准确处理。",
        )
        return await self._async_finalize_turn(
            user_input,
            chat_log,
            started,
            {
                **_local_route_trace(
                    "local_multi_intent_clarify",
                    "multi_intent_planner",
                    first_response,
                    route_decision,
                ),
                "terminal_outcome": "clarify",
                "outcome_verdict": {
                    "answerable": False,
                    "reason": reason,
                    "completed_subtasks": completed_subtasks,
                },
                "route_decision": {
                    **route_decision.as_dict(),
                    "metadata": {
                        **dict(route_decision.metadata),
                        "multi_intent": True,
                        "subtasks": [
                            subtask.as_dict() for subtask in multi_intent_plan.subtasks
                        ],
                        "completed_subtasks": completed_subtasks,
                        "clarification_reason": reason,
                    },
                },
            },
            run_id,
            turn_token,
        )

    async def _async_finalize_turn(  # noqa: PLR0913, PLR0915, PLR0917
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        started: float,
        route_trace: dict[str, Any],
        run_id: str,
        turn_token: TurnToken,
        committed_first_response: FirstResponseDecision | None = None,
        committed_route_decision: RouteDecision | None = None,
    ) -> conversation.ConversationResult:
        """Build the HA result, clean TTS, and record diagnostics."""
        options = self.entry.options
        runtime = self.entry.runtime_data
        if not runtime.turn_controller.is_current(turn_token):
            return await self._async_finalize_stale_turn(
                user_input,
                chat_log,
                started,
                route_trace,
                run_id,
                turn_token,
            )
        result = conversation.async_get_result_from_chat_log(user_input, chat_log)
        raw_spoken = result.response.speech.get("plain", {}).get("speech", "")
        if not raw_spoken.strip() and committed_first_response is not None:
            fallback_spoken = _empty_response_fallback(committed_first_response)
            if fallback_spoken:
                raw_spoken = fallback_spoken
                result.response.async_set_speech(raw_spoken)
                self._mark_run(
                    runtime,
                    run_id,
                    "fallback_final",
                    attrs={
                        "reason": "empty_response",
                        "task_type": committed_first_response.task_type,
                    },
                )

        grounding = await _async_grounding_for_turn(
            runtime,
            options,
            user_input.text,
            raw_spoken,
            chat_log.content,
        )
        grounded_spoken = grounding.text
        if grounding.status != "not_required":
            self._mark_run(
                runtime,
                run_id,
                "cheap_grounding",
                status="error"
                if grounding.status
                in {"no_answer", "no_evidence", "unsupported", "verifier_error"}
                else "ok",
                attrs=grounding.as_dict(),
            )
        if grounded_spoken:
            max_sentences = 4 if route_trace.get("kind") == "local_multi_intent" else 2
            result.response.async_set_speech(
                markdown_to_spoken_text(grounded_spoken, max_sentences=max_sentences)
            )
            self._mark_run(runtime, run_id, "tts_cleaned")
        assistant_text = result.response.speech.get("plain", {}).get("speech", "")
        _safe_assistant_text, output_modified, output_reason = enforce_output_contract(
            assistant_text
        )
        output_failed = output_modified
        if output_modified:
            self._mark_run(
                runtime,
                run_id,
                "output_contract_validator",
                status="error",
                attrs={
                    "reason": output_reason,
                    "reason_label": output_contract_reason_label(output_reason),
                    "retry_attempted": True,
                },
            )
            repaired_text = await self._async_repair_output_contract(
                user_input,
                chat_log,
                run_id,
                output_reason,
                assistant_text,
                committed_route_decision,
            )
            if repaired_text:
                repaired_safe, repaired_modified, repaired_reason = (
                    enforce_output_contract(repaired_text)
                )
                if not repaired_modified:
                    output_failed = False
                    assistant_text = repaired_safe
                    result.response.async_set_speech(assistant_text)
                    self._mark_run(
                        runtime,
                        run_id,
                        "output_contract_retry",
                        attrs={
                            "reason": output_reason,
                            "reason_label": output_contract_reason_label(output_reason),
                            "result": "repaired",
                        },
                    )
                else:
                    assistant_text = output_contract_error_speech(
                        repaired_reason or output_reason,
                        retry_failed=True,
                    )
                    result.response.async_set_speech(assistant_text)
                    self._mark_run(
                        runtime,
                        run_id,
                        "output_contract_retry",
                        status="error",
                        attrs={
                            "reason": output_reason,
                            "repair_reason": repaired_reason,
                            "reason_label": output_contract_reason_label(
                                repaired_reason or output_reason
                            ),
                            "result": "repair_failed_contract",
                        },
                    )
            else:
                assistant_text = output_contract_error_speech(
                    output_reason,
                    retry_failed=True,
                )
                result.response.async_set_speech(assistant_text)
                self._mark_run(
                    runtime,
                    run_id,
                    "output_contract_retry",
                    status="error",
                    attrs={
                        "reason": output_reason,
                        "reason_label": output_contract_reason_label(output_reason),
                        "result": "repair_unavailable",
                    },
                )
        if output_failed:
            route_trace = {
                **route_trace,
                "terminal_outcome": "failed",
                "outcome_verdict": {
                    "answerable": False,
                    "reason": "output_contract_failed",
                },
            }
        frame_stack = self._dialogue_frames.get(
            dialogue_pending_key(
                user_input.conversation_id,
                getattr(user_input, "device_id", "") or "",
                self.entry.entry_id,
            )
        )
        awaiting_reply = bool(frame_stack and frame_stack.active_frame())
        result.continue_conversation = bool(
            assistant_text.strip()
            and not output_failed
            and (awaiting_reply or assistant_text.rstrip().endswith(("?", "？", ";")))
        )
        self._mark_run(
            runtime,
            run_id,
            "conversation_continuation",
            attrs={
                "requested": result.continue_conversation,
                "awaiting_reply": awaiting_reply,
                "source": "final_speech_and_dialogue",
            },
        )
        if not route_trace.get("skip_memory_record"):
            await runtime.memory.async_record_turn(
                user_input.conversation_id,
                user_input.text,
                assistant_text,
            )
        latency_ms = int((time.monotonic() - started) * 1000)
        status = "error" if output_failed else _trace_status(assistant_text)
        self._final_feedback(runtime, run_id, status, latency_ms, assistant_text)
        timeline = runtime.voice_runs.finish(
            run_id,
            status=status,
            route=str(route_trace.get("kind") or ""),
            provider=str((route_trace.get("provider") or {}).get("name") or ""),
            latency_ms=latency_ms,
        )
        await runtime.trace_store.async_record_turn(
            options,
            TraceTurn(
                conversation_id=user_input.conversation_id,
                user_text=user_input.text,
                assistant_text=assistant_text,
                route=route_trace,
                latency_ms=latency_ms,
                status=status,
                timeline=timeline,
                raw_payload={
                    "input": {
                        "text": user_input.text,
                        "conversation_id": user_input.conversation_id or "",
                        "language": getattr(user_input, "language", "") or "",
                        "device_id": getattr(user_input, "device_id", "") or "",
                    },
                    "route": route_trace,
                    "timeline": timeline,
                    "tool_events": _tool_events_from_content(
                        chat_log.content,
                        user_input.text,
                    ),
                    "messages": _content_to_messages(chat_log.content),
                    "speech": {
                        "raw": raw_spoken,
                        "grounded": grounded_spoken,
                        "final": assistant_text,
                        "tts_cleaned": bool(raw_spoken),
                    },
                    "grounding": grounding.as_dict(),
                    "earcon_events": runtime.feedback.earcons_for_turn(run_id),
                    "display_status_events": runtime.feedback.display_events_for_turn(
                        run_id
                    ),
                    "first_response_audio_events": (
                        runtime.feedback.first_response_audio_for_turn(run_id)
                    ),
                },
                run_id=run_id,
            ),
        )
        async_finish = getattr(runtime.turn_controller, "async_finish", None)
        if callable(async_finish):
            await async_finish(turn_token)
        else:
            runtime.turn_controller.finish(turn_token)
        return result

    async def _async_repair_output_contract(  # noqa: PLR0913, PLR0917
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        run_id: str,
        unsafe_reason: str,
        unsafe_text: str,
        route_decision: RouteDecision | None,
    ) -> str:
        """Run one bounded repair pass for unsafe final speech."""
        runtime = self.entry.runtime_data
        options = self.entry.options
        base_route = select_model_route(user_input.text, options, route_decision)
        route = _output_repair_route(base_route)
        messages = _output_contract_repair_messages(
            user_input.text,
            chat_log.content,
            unsafe_reason,
            unsafe_text,
        )
        try:
            result = await async_chat_completion_with_fallback(
                session=runtime.session,
                primary_client=runtime.client,
                route=route,
                options=options,
                messages=messages,
                tools=None,
                tool_choice="none",
                temperature=min(
                    float(options.get(CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE)),
                    0.2,
                ),
                top_p=min(float(options.get(CONF_TOP_P, RECOMMENDED_TOP_P)), 0.9),
                selector=runtime.provider_selector,
                processing_cues=False,
            )
        except LLMGatewayError as err:
            self._mark_run(
                runtime,
                run_id,
                "output_contract_retry_provider",
                status="error",
                attrs={
                    "reason": unsafe_reason,
                    "error": type(err).__name__,
                    "model": route.model,
                },
            )
            return ""

        self._mark_run(
            runtime,
            run_id,
            "output_contract_retry_provider",
            attrs={
                "reason": unsafe_reason,
                "provider": result.provider.get("name"),
                "fallback_used": result.provider.get("fallback_used"),
                "attempts": len(result.attempts),
                "model": route.model,
            },
        )
        content = str(result.message.get("content") or "").strip()
        return markdown_to_spoken_text(content, max_sentences=2)

    async def _async_finalize_stale_turn(  # noqa: PLR0913, PLR0917
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        started: float,
        route_trace: dict[str, Any],
        run_id: str,
        turn_token: TurnToken,
    ) -> conversation.ConversationResult:
        """Finish a stale turn without emitting user-visible output."""
        options = self.entry.options
        runtime = self.entry.runtime_data
        attrs = runtime.turn_controller.stale_attrs(turn_token)
        self._mark_run(
            runtime,
            run_id,
            "stale_result_discarded",
            status="cancelled",
            attrs=attrs,
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        timeline = runtime.voice_runs.finish(
            run_id,
            status="cancelled",
            route=str(route_trace.get("kind") or "cancelled"),
            provider="turn_controller",
            latency_ms=latency_ms,
        )
        await runtime.trace_store.async_record_turn(
            options,
            TraceTurn(
                conversation_id=user_input.conversation_id,
                user_text=user_input.text,
                assistant_text="",
                route={**route_trace, "cancelled": True, "turn": attrs},
                latency_ms=latency_ms,
                status="cancelled",
                timeline=timeline,
                raw_payload={
                    "input": {
                        "text": user_input.text,
                        "conversation_id": user_input.conversation_id or "",
                        "language": getattr(user_input, "language", "") or "",
                        "device_id": getattr(user_input, "device_id", "") or "",
                    },
                    "route": {**route_trace, "cancelled": True, "turn": attrs},
                    "timeline": timeline,
                    "tool_events": _tool_events_from_content(
                        chat_log.content,
                        user_input.text,
                    ),
                    "messages": _content_to_messages(chat_log.content),
                    "speech": {
                        "raw": "",
                        "grounded": "",
                        "final": "",
                        "tts_cleaned": False,
                    },
                    "grounding": {"status": "not_required"},
                    "earcon_events": runtime.feedback.earcons_for_turn(run_id),
                    "display_status_events": runtime.feedback.display_events_for_turn(
                        run_id
                    ),
                    "first_response_audio_events": (
                        runtime.feedback.first_response_audio_for_turn(run_id)
                    ),
                },
                run_id=run_id,
            ),
        )
        async_dispose = getattr(runtime.turn_controller, "async_dispose_turn", None)
        if callable(async_dispose):
            await async_dispose(turn_token.turn_id)
        response = IntentResponse(language=getattr(user_input, "language", "") or "zh")
        return conversation.ConversationResult(
            response=response,
            conversation_id=user_input.conversation_id,
        )

    def _mark_run(
        self,
        runtime: LLMGatewayRuntimeData,
        run_id: str,
        stage: str,
        *,
        status: str = "ok",
        attrs: dict[str, Any] | None = None,
    ) -> None:
        """Record a timeline event and deterministic feedback side effects."""
        event = runtime.voice_runs.mark(run_id, stage, status=status, attrs=attrs)
        if event is None:
            return
        event_payload = event.get("payload")
        event_payload = event_payload if isinstance(event_payload, dict) else {}
        event_attrs = {
            str(key): value
            for key, value in event_payload.items()
            if str(key) != "status"
        }
        event_t_ms = int(event.get("monotonic_ms") or 0)
        event_status = str(event_payload.get("status") or status)
        if stage == "first_response" and (
            event_attrs.get("spoken_hint") or event_attrs.get("audio_suppressed_reason")
        ):
            runtime.first_response_player.schedule(
                turn_id=run_id,
                t_ms=event_t_ms,
                attrs=event_attrs,
                marker=runtime.voice_runs.mark,
            )
        earcon, display = VoiceFeedbackPolicy(runtime.feedback).pipeline_event(
            turn_id=run_id,
            stage=stage,
            t_ms=event_t_ms,
            status=event_status,
            attrs=event_attrs,
        )
        self._schedule_kukui_display_phase(
            stage=stage,
            display=display,
            attrs=event_attrs,
            run_id=run_id,
        )
        if earcon or display:
            runtime.voice_runs.mark(
                run_id,
                "feedback",
                attrs=feedback_trace_attrs(earcon, display),
            )

    def _schedule_kukui_display_phase(
        self,
        *,
        stage: str,
        display: dict[str, Any] | None,
        attrs: dict[str, Any],
        run_id: str,
    ) -> None:
        """Forward semantic processing sub-phases to kukui-display-agent asynchronously."""
        phase = ""
        detail = ""
        if display and str(display.get("state") or "") in {
            "searching",
            "executing",
            "clarifying",
            "confirming",
        }:
            phase = str(display["state"])
        elif stage == "tool_call":
            names = [str(n) for n in (attrs.get("names") or ()) if n]
            if any(n.startswith("Hass") or "." in n for n in names):
                phase = "executing"
                detail = ",".join(names[:2])[:48]
        if not phase:
            return
        if not self.hass.services.has_service("rest_command", "kukui_voice_event"):
            return
        payload = {
            "source": "llm_gateway",
            "phase": phase,
            "status": "ok",
            "detail": detail,
            "turn_id": run_id,
        }
        self.hass.async_create_task(
            self.hass.services.async_call(
                "rest_command",
                "kukui_voice_event",
                payload,
                blocking=False,
            )
        )

    def _final_feedback(
        self,
        runtime: LLMGatewayRuntimeData,
        run_id: str,
        status: str,
        latency_ms: int,
        assistant_text: str,
    ) -> None:
        """Emit final display feedback after the spoken result is known."""
        display = VoiceFeedbackPolicy(runtime.feedback).final_status(
            turn_id=run_id,
            status=status,
            t_ms=latency_ms,
            short_text=assistant_text,
        )
        runtime.voice_runs.mark(
            run_id,
            "display_status",
            attrs={
                "display_state": display.get("state"),
                "short_text": display.get("short_text"),
                "deep_link": display.get("deep_link"),
            },
        )

    async def _async_request_local_barge_in(
        self,
        runtime: LLMGatewayRuntimeData,
        run_id: str,
        previous_turn_id: str,
    ) -> None:
        """Ask the local display-agent adapter to stop old playback."""
        service_domain = "rest_command"
        service_name = "kukui_voice_barge_in"
        attrs = {
            "service": f"{service_domain}.{service_name}",
            "request_id": run_id,
            "previous_turn_id": previous_turn_id,
            "new_turn_id": run_id,
        }
        if not self.hass.services.has_service(service_domain, service_name):
            self._mark_run(
                runtime,
                run_id,
                "barge_in_requested",
                status="error",
                attrs={**attrs, "reason": "missing_local_barge_in_service"},
            )
            return
        try:
            await self.hass.services.async_call(
                service_domain,
                service_name,
                {
                    "reason": "superseded_by_new_turn",
                    "request_id": run_id,
                    "previous_turn_id": previous_turn_id,
                    "new_turn_id": run_id,
                },
                blocking=False,
            )
        except (HomeAssistantError, ValueError, TypeError) as err:
            self._mark_run(
                runtime,
                run_id,
                "barge_in_requested",
                status="error",
                attrs={**attrs, "reason": type(err).__name__},
            )
            return
        self._mark_run(runtime, run_id, "barge_in_requested", attrs=attrs)

    async def _async_mount_media_ducking(
        self,
        runtime: LLMGatewayRuntimeData,
        turn_token: TurnToken,
    ) -> None:
        """Temporarily duck playing media_player volumes with LIFO turn restoration."""
        if not self.hass.services.has_service("media_player", "volume_set"):
            return
        register_disposer = getattr(runtime.turn_controller, "register_disposer", None)
        if not callable(register_disposer):
            return
        for st in self.hass.states.async_all("media_player"):
            if st.state != "playing":
                continue
            raw_vol = (st.attributes or {}).get("volume_level")
            try:
                orig_vol = float(raw_vol)
            except (TypeError, ValueError):
                continue
            if orig_vol <= 0.25:
                continue
            duck_vol = round(max(0.12, min(0.20, orig_vol * 0.35)), 2)
            try:
                await self.hass.services.async_call(
                    "media_player",
                    "volume_set",
                    {"entity_id": st.entity_id, "volume_level": duck_vol},
                    blocking=True,
                )
            except Exception:  # noqa: BLE001
                continue

            async def _restore_media_volume(eid: str = st.entity_id, vol: float = orig_vol) -> None:
                if self.hass.services.has_service("media_player", "volume_set"):
                    await self.hass.services.async_call(
                        "media_player",
                        "volume_set",
                        {"entity_id": eid, "volume_level": vol},
                        blocking=True,
                    )

            register_disposer(turn_token, _restore_media_volume)

    async def _async_compose_turn_context(
        self,
        chat_log: conversation.ChatLog,
        runtime: LLMGatewayRuntimeData,
        request: TurnContextRequest,
        run_id: str,
    ) -> None:
        """Compose and inject bounded context for a model-backed turn."""
        messages = _content_to_messages(chat_log.content)
        existing_system = [
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "system"
        ]
        time_state = getattr(runtime, "time_context_state", None)
        if not isinstance(time_state, dict):
            time_state = {}
        contributors = (
            ExistingContextContributor(existing_system),
            StaticContextContributor(
                "voice_response_contract",
                VOICE_RESPONSE_CONTRACT,
            ),
            TimeContextContributor(self.hass, time_state),
            MemoryContextContributor(
                runtime.memory,
                guest_mode=bool(getattr(runtime, "guest_mode", False)),
                skip_session_turns=len(
                    [
                        m
                        for m in chat_log.content
                        if getattr(m, "role", "") == "user"
                    ]
                )
                >= 2,
            ),
        )
        composition = await TurnContextComposer().async_compose(
            request,
            contributors,
        )
        for item in reversed(composition.injected):
            if "<system-reminder>" in item.content:
                chat_log.content[:] = [
                    existing
                    for existing in chat_log.content
                    if not (
                        isinstance(existing, conversation.SystemContent)
                        and "<system-reminder>" in str(existing.content or "")
                    )
                ]
            if (
                item.id == "session_memory"
                or _SESSION_MEMORY_PREFIX in item.content
            ):
                chat_log.content[:] = [
                    existing
                    for existing in chat_log.content
                    if not (
                        isinstance(existing, conversation.SystemContent)
                        and _SESSION_MEMORY_PREFIX in str(existing.content or "")
                    )
                ]
            _insert_system_once(chat_log.content, item.content, index=1)
        self._mark_run(
            runtime,
            run_id,
            "context_composed",
            attrs=composition.trace_attrs(
                include_content=bool(
                    self.entry.options.get(CONF_TRACE_INCLUDE_RAW_MESSAGES, False)
                )
            ),
        )

    async def _async_run_chat_log(  # noqa: C901, PLR0911, PLR0912, PLR0913, PLR0915, PLR0917
        self,
        chat_log: conversation.ChatLog,
        route: ModelRoute,
        user_text: str,
        run_id: str,
        first_response: FirstResponseDecision,
        turn_token: TurnToken,
        route_decision: RouteDecision,
        *,
        ephemeral_system_prompts: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """Drive the model, executing tool calls until it returns a final answer."""
        runtime = self.entry.runtime_data
        client: LLMGatewayClient = runtime.client
        options = self.entry.options
        provider_runs: list[dict[str, Any]] = []

        tools: list[dict[str, Any]] | None = None
        if chat_log.llm_api:
            tools = [
                _format_tool(tool, chat_log.llm_api.custom_serializer)
                for tool in chat_log.llm_api.tools
            ]
        external_tools = enabled_external_tools(options, hass=self.hass)
        if external_tools:
            specs = [
                spec
                for declaration in external_tools
                for spec in build_external_tool_specs(declaration, options, hass=self.hass)
            ]
            tools = [*(tools or []), *specs]
        effective_allowed = effective_allowed_tools(
            route_decision, user_text=user_text
        )
        tools = _filter_visible_tools(tools, route_decision, user_text=user_text)
        self._mark_run(
            runtime,
            run_id,
            "visible_tool_schema",
            attrs={
                "allowed_tools": sorted(effective_allowed),
                "visible_tool_schema": [_tool_name(tool) for tool in tools or []],
                "task_type": route_decision.task_type,
            },
        )

        force_tool_call = False
        force_final = False
        total_executed_tools = 0
        mutation_retry_used = False
        tool_counts: dict[tuple[str, str], int] = {}
        _mutating_families = {
            "list_management",
            "home_control",
            "timer_control",
            "household_mode",
            "intercom",
        }
        for iteration in range(1, MAX_TOOL_ITERATIONS + 1):
            if self._turn_is_stale(
                runtime, run_id, turn_token, reason="stale_before_provider"
            ):
                return provider_runs
            effective_tools = None if (force_final or not tools) else tools
            messages, elided = bound_model_messages(
                content_to_messages(chat_log.content),
                strip_prior_tool_turns=True,
                drop_error_speeches=(GATEWAY_ERROR_SPEECH,),
            )
            inventory_trimmed = False
            if not _needs_ha_entity_inventory(effective_tools, route_decision):
                messages, inventory_trimmed = _trim_entity_inventory_prompt(messages)
            outbound_ephemeral: list[dict[str, Any]] = [
                {"role": "system", "content": note}
                for note in ephemeral_system_prompts
                if note
            ]
            if force_final:
                outbound_ephemeral.append(
                    {"role": "system", "content": FORCED_FINAL_CONTRACT}
                )
            if detect_utterance_language(user_text) == "en":
                outbound_ephemeral.append(
                    {
                        "role": "system",
                        "content": "The user is speaking English. Reply strictly in natural, concise English (no Chinese).",
                    }
                )
            if outbound_ephemeral:
                messages = [*messages, *outbound_ephemeral]
            if elided:
                self._mark_run(
                    runtime,
                    run_id,
                    "history_bounded",
                    attrs={"elided": elided, "iteration": iteration},
                )
            if inventory_trimmed:
                self._mark_run(
                    runtime,
                    run_id,
                    "entity_inventory_trimmed",
                    attrs={"iteration": iteration, "task_type": route_decision.task_type},
                )
            LOGGER.info(
                "Conversation model turn iteration=%d route=%s model=%s "
                "messages=%d tools=%d forced_final=%s",
                iteration,
                route.kind,
                route.model,
                len(messages),
                len(effective_tools or []),
                force_final,
            )
            self._mark_run(
                runtime,
                run_id,
                "llm_iteration_start",
                attrs={
                    "iteration": iteration,
                    "route": route.kind,
                    "model": route.model,
                    "forced_final": force_final,
                },
            )
            can_stream_final = (
                getattr(chat_log, "delta_listener", None) is not None
                and (not effective_tools or force_final)
                and not (
                    total_executed_tools == 0
                    and (
                        route_decision.task_family in _mutating_families
                        or bool(_USER_MUTATION_INTENT_RE.search(user_text))
                    )
                )
            )
            if can_stream_final:
                try:
                    stream_result_holder: dict[str, Any] = {}
                    sanitizer = _StreamSpeechSanitizer()
                    emitted_chars = 0

                    async def _delta_gen():
                        nonlocal emitted_chars
                        yield {"role": "assistant"}
                        async for item in async_stream_chat_completion_with_fallback(
                            session=runtime.session,
                            primary_client=client,
                            route=route,
                            options=options,
                            messages=messages,
                            tools=None,
                            tool_choice=None,
                            temperature=options.get(
                                CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE
                            ),
                            top_p=options.get(CONF_TOP_P, RECOMMENDED_TOP_P),
                            selector=runtime.provider_selector,
                            processing_cue_delay_s=first_response.processing_cue_delay_s,
                        ):
                            if self._turn_is_stale(
                                runtime,
                                run_id,
                                turn_token,
                                reason="stale_during_stream",
                                iteration=iteration,
                            ):
                                return
                            if item.get("type") == "delta":
                                clean = sanitizer.feed(str(item.get("content") or ""))
                                if clean:
                                    emitted_chars += len(clean)
                                    yield {"content": clean}
                            elif item.get("type") == "result":
                                stream_result_holder["result"] = item["result"]
                        tail = sanitizer.flush()
                        if tail:
                            emitted_chars += len(tail)
                            yield {"content": tail}

                    async for _ in chat_log.async_add_delta_content_stream(
                        self.entity_id, _delta_gen()
                    ):
                        pass

                    last_item = chat_log.content[-1] if chat_log.content else None
                    has_assistant = (
                        isinstance(last_item, conversation.AssistantContent)
                        and bool(str(last_item.content or "").strip())
                    )
                    if emitted_chars == 0 or not has_assistant:
                        LOGGER.warning(
                            "Stream produced empty assistant content (model=%s); retrying non-streaming",
                            route.model,
                        )
                        force_final = True
                        can_stream_final = False
                    else:
                        fallback_result = stream_result_holder.get("result")
                        if fallback_result is not None:
                            self._mark_run(
                                runtime,
                                run_id,
                                "provider_complete",
                                attrs={
                                    "iteration": iteration,
                                    "provider": fallback_result.provider.get("name"),
                                    "fallback_used": fallback_result.provider.get(
                                        "fallback_used"
                                    ),
                                    "attempts": len(fallback_result.attempts),
                                    "streamed": True,
                                },
                            )
                            provider_runs.append(
                                {
                                    "iteration": iteration,
                                    "provider": fallback_result.provider,
                                    "attempts": fallback_result.attempts,
                                    "streamed": True,
                                }
                            )
                        if (
                            total_executed_tools == 0
                            and not force_final
                            and (
                                route_decision.task_family in _mutating_families
                                or bool(_USER_MUTATION_INTENT_RE.search(user_text))
                            )
                            and _MUTATION_CLAIM_RE.search(str(last_item.content or ""))
                        ):
                            self._mark_run(
                                runtime,
                                run_id,
                                "unverified_mutation_claim_blocked",
                                status="error",
                                attrs={"iteration": iteration, "streamed": True},
                            )
                            last_item.content = (
                                "Sorry, I couldn't actually perform that action."
                                if detect_utterance_language(user_text) == "en"
                                else "抱歉，刚才未能实际执行这个操作，请再试一次。"
                            )
                        return provider_runs
                except LLMGatewayError as err:
                    LOGGER.error("Error streaming from the gateway: %s", err)
                    self._mark_run(
                        runtime,
                        run_id,
                        "provider_error",
                        status="error",
                        attrs={"error": type(err).__name__, "streamed": True},
                    )
                    error_content = conversation.AssistantContent(
                        agent_id=self.entity_id,
                        content=GATEWAY_ERROR_SPEECH,
                    )
                    async for _tool_result in chat_log.async_add_assistant_content(
                        error_content
                    ):
                        pass
                    return provider_runs

            try:
                tool_choice = (
                    "none"
                    if force_final
                    else _tool_choice_for_turn(
                        user_text,
                        effective_tools,
                        force_tool_call=force_tool_call,
                        force_live_context=(
                            _is_live_context_task_type(first_response.task_type)
                            and iteration == 1
                        ),
                        require_grounding=iteration == 1,
                        route_decision=route_decision,
                    )
                )
                fallback_result = await async_chat_completion_with_fallback(
                    session=runtime.session,
                    primary_client=client,
                    route=route,
                    options=options,
                    messages=messages,
                    tools=effective_tools,
                    tool_choice=tool_choice,
                    temperature=options.get(CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE),
                    top_p=options.get(CONF_TOP_P, RECOMMENDED_TOP_P),
                    selector=runtime.provider_selector,
                    processing_cue_delay_s=first_response.processing_cue_delay_s,
                )
                message = fallback_result.message
                self._mark_run(
                    runtime,
                    run_id,
                    "provider_complete",
                    attrs={
                        "iteration": iteration,
                        "provider": fallback_result.provider.get("name"),
                        "fallback_used": fallback_result.provider.get("fallback_used"),
                        "attempts": len(fallback_result.attempts),
                    },
                )
                provider_runs.append(
                    {
                        "iteration": iteration,
                        "provider": fallback_result.provider,
                        "attempts": fallback_result.attempts,
                    }
                )
                if self._turn_is_stale(
                    runtime,
                    run_id,
                    turn_token,
                    reason="stale_after_provider",
                    iteration=iteration,
                ):
                    return provider_runs
            except LLMGatewayError as err:
                LOGGER.error("Error talking to the gateway: %s", err)
                self._mark_run(
                    runtime,
                    run_id,
                    "provider_error",
                    status="error",
                    attrs={"error": type(err).__name__},
                )
                error_content = conversation.AssistantContent(
                    agent_id=self.entity_id,
                    content=GATEWAY_ERROR_SPEECH,
                )
                async for _tool_result in chat_log.async_add_assistant_content(
                    error_content
                ):
                    pass
                return provider_runs

            content = conversation.AssistantContent(
                agent_id=self.entity_id,
                content=message.get("content") or None,
                tool_calls=_parse_tool_calls(
                    message.get("tool_calls"),
                    user_text,
                )
                or None,
            )
            if not content.tool_calls and not str(content.content or "").strip():
                reasoning_chars = len(
                    str(
                        message.get("reasoning_content")
                        or message.get("reasoning")
                        or ""
                    )
                )
                LOGGER.warning(
                    "Non-streaming completion returned empty content (model=%s, reasoning_chars=%d, messages=%d)",
                    route.model,
                    reasoning_chars,
                    len(messages),
                )
                last_user_msg = next(
                    (m for m in reversed(messages) if m.get("role") == "user"),
                    None,
                )
                non_sys_count = sum(1 for m in messages if m.get("role") != "system")
                if iteration == 1 and non_sys_count > 1 and last_user_msg is not None:
                    clean_messages = [
                        *[m for m in messages if m.get("role") == "system"],
                        last_user_msg,
                    ]
                    with contextlib.suppress(LLMGatewayError):
                        clean_retry = await async_chat_completion_with_fallback(
                            session=runtime.session,
                            primary_client=client,
                            route=route,
                            options=options,
                            messages=clean_messages,
                            tools=effective_tools,
                            tool_choice=tool_choice,
                            temperature=options.get(
                                CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE
                            ),
                            top_p=options.get(CONF_TOP_P, RECOMMENDED_TOP_P),
                            selector=runtime.provider_selector,
                            processing_cue_delay_s=None,
                        )
                        retry_msg = clean_retry.message
                        retry_calls = (
                            _parse_tool_calls(retry_msg.get("tool_calls"), user_text)
                            or None
                        )
                        retry_text = retry_msg.get("content") or None
                        if retry_calls or str(retry_text or "").strip():
                            content = conversation.AssistantContent(
                                agent_id=self.entity_id,
                                content=retry_text,
                                tool_calls=retry_calls,
                            )
                if not content.tool_calls and not str(content.content or "").strip():
                    fallback_msg = (
                        _empty_response_fallback(first_response)
                        or GATEWAY_ERROR_SPEECH
                    )
                    content = conversation.AssistantContent(
                        agent_id=self.entity_id,
                        content=fallback_msg,
                    )
            if (
                not content.tool_calls
                and total_executed_tools == 0
                and not force_final
                and (
                    route_decision.task_family in _mutating_families
                    or bool(_USER_MUTATION_INTENT_RE.search(user_text))
                )
                and _MUTATION_CLAIM_RE.search(str(content.content or ""))
            ):
                if effective_tools and not mutation_retry_used:
                    mutation_retry_used = True
                    self._mark_run(
                        runtime,
                        run_id,
                        "unverified_mutation_claim_retry",
                        status="error",
                        attrs={"iteration": iteration, "task_family": route_decision.task_family},
                    )
                    last_user_msg = next(
                        (m for m in reversed(messages) if m.get("role") == "user"),
                        {"role": "user", "content": user_text},
                    )
                    guard_messages = [
                        *[m for m in messages if m.get("role") == "system"],
                        {
                            "role": "system",
                            "content": (
                                "你刚才在没有调用任何工具的情况下声称已完成操作。"
                                "请立即调用对应工具实际执行；如果无法执行，请如实说明。"
                            ),
                        },
                        last_user_msg,
                    ]
                    with contextlib.suppress(LLMGatewayError):
                        retry_res = await async_chat_completion_with_fallback(
                            session=runtime.session,
                            primary_client=client,
                            route=route,
                            options=options,
                            messages=guard_messages,
                            tools=effective_tools,
                            tool_choice="required",
                            temperature=options.get(
                                CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE
                            ),
                            top_p=options.get(CONF_TOP_P, RECOMMENDED_TOP_P),
                            selector=runtime.provider_selector,
                            processing_cue_delay_s=None,
                        )
                        retry_msg = retry_res.message
                        retry_calls = (
                            _parse_tool_calls(retry_msg.get("tool_calls"), user_text)
                            or None
                        )
                        retry_text = retry_msg.get("content") or None
                        content = conversation.AssistantContent(
                            agent_id=self.entity_id,
                            content=retry_text,
                            tool_calls=retry_calls,
                        )
                if not content.tool_calls and _MUTATION_CLAIM_RE.search(
                    str(content.content or "")
                ):
                    self._mark_run(
                        runtime,
                        run_id,
                        "unverified_mutation_claim_blocked",
                        status="error",
                        attrs={"iteration": iteration, "task_family": route_decision.task_family},
                    )
                    content = conversation.AssistantContent(
                        agent_id=self.entity_id,
                        content=(
                            "Sorry, I couldn't actually perform that action."
                            if detect_utterance_language(user_text) == "en"
                            else "抱歉，刚才未能实际执行这个操作，请再试一次。"
                        ),
                    )
            if content.tool_calls:
                if self._turn_is_stale(
                    runtime,
                    run_id,
                    turn_token,
                    reason="stale_before_tool_execution",
                    iteration=iteration,
                ):
                    return provider_runs
                if force_final:
                    for tool_call in content.tool_calls:
                        self._mark_run(
                            runtime,
                            run_id,
                            "tool_call_suppressed",
                            status="error",
                            attrs={
                                "iteration": iteration,
                                "name": tool_call.tool_name,
                                "reason": "forced_final_tool_call",
                            },
                        )
                    await self._speak(
                        chat_log,
                        content.content or TOOL_LOOP_GUARD_SPEECH,
                    )

                    return provider_runs

                LOGGER.info(
                    "Assistant tool calls iteration=%d names=%s",
                    iteration,
                    ",".join(call.tool_name for call in content.tool_calls),
                )
                self._mark_run(
                    runtime,
                    run_id,
                    "tool_call",
                    attrs={
                        "iteration": iteration,
                        "names": [call.tool_name for call in content.tool_calls],
                    },
                )
                suppressed = [
                    (tool_call, reason)
                    for tool_call in content.tool_calls
                    if (reason := _duplicate_tool_reason(tool_call, tool_counts))
                    is not None
                ]
                if suppressed:
                    for tool_call, reason in suppressed:
                        self._mark_run(
                            runtime,
                            run_id,
                            "tool_call_suppressed",
                            status="error",
                            attrs={
                                "iteration": iteration,
                                "name": tool_call.tool_name,
                                "reason": reason,
                            },
                        )
                    if content.content:
                        await self._speak(chat_log, content.content)

                        return provider_runs
                    force_final = True
                    self._mark_run(
                        runtime,
                        run_id,
                        "forced_final",
                        attrs={"reason": suppressed[0][1], "iteration": iteration},
                    )
                    continue

                policy_block = self._policy_block(
                    content.tool_calls,
                    user_text,
                    route_decision,
                )
                if policy_block:
                    prompt, block_attrs = policy_block
                    self._mark_run(
                        runtime,
                        run_id,
                        "tool_policy_block",
                        status="error",
                        attrs={"iteration": iteration, **block_attrs},
                    )
                    await self._speak(chat_log, prompt)

                    return provider_runs
                _record_tool_calls(content.tool_calls, tool_counts)
                total_executed_tools += len(content.tool_calls)
            async for tool_result in chat_log.async_add_assistant_content(content):
                result = tool_result.result.data
                if _is_action_tool(tool_result.tool_name):
                    force_tool_call = tool_result.result.error or "error" in result
                LOGGER.info(
                    "Tool result iteration=%d name=%s success=%s error=%s",
                    iteration,
                    tool_result.tool_name,
                    not tool_result.result.error and "error" not in result,
                    result.get("error", "none"),
                )
                self._mark_run(
                    runtime,
                    run_id,
                    "tool_result",
                    status="error"
                    if tool_result.result.error or "error" in result
                    else "ok",
                    attrs={"name": tool_result.tool_name, "iteration": iteration},
                )
                if (
                    _is_live_context_task_type(first_response.task_type)
                    and canonical_ha_tool_name(tool_result.tool_name)
                    == LIVE_CONTEXT_TOOL_NAME
                    and not tool_result.result.error
                    and "error" not in result
                ):
                    force_final = True
                    self._mark_run(
                        runtime,
                        run_id,
                        "forced_final",
                        attrs={
                            "reason": "weather_live_context_ready",
                            "iteration": iteration,
                        },
                    )

            if content.tool_calls and self._turn_is_stale(
                runtime,
                run_id,
                turn_token,
                reason="stale_before_external_tool",
                iteration=iteration,
            ):
                return provider_runs

            external_calls = []
            for tool_call in content.tool_calls or []:
                if not tool_call.external:
                    continue
                declaration = find_external_tool(tool_call.tool_name)
                if declaration is not None:
                    external_calls.append((tool_call, declaration))

            if external_calls:
                results = await execute_external_tools(
                    external_calls,
                    runtime.session,
                    options,
                    hass=self.hass,
                    on_start=lambda call, _iteration=iteration: self._mark_run(
                        runtime,
                        run_id,
                        "search_started"
                        if call.tool_name == SEARCH_TOOL_NAME
                        else "external_tool_started",
                        attrs={
                            "name": call.tool_name,
                            "iteration": _iteration,
                            "query": str(call.tool_args.get("query") or ""),
                            "interaction_state": (
                                "searching"
                                if call.tool_name == SEARCH_TOOL_NAME
                                else "executing"
                            ),
                            "spoken_hint": (
                                decl.spoken_hint
                                if (decl := find_external_tool(call.tool_name))
                                else ""
                            ),
                        },
                    ),
                    on_result=lambda call, result, _iteration=iteration: self._mark_run(
                        runtime,
                        run_id,
                        "search_result"
                        if call.tool_name == SEARCH_TOOL_NAME
                        else "external_tool_result",
                        status="error" if "error" in result else "ok",
                        attrs={"name": call.tool_name, "iteration": _iteration},
                    ),
                )
                for tool_call, result in results:
                    chat_log.async_add_assistant_content_without_tools(
                        conversation.ToolResultContent(
                            agent_id=self.entity_id,
                            tool_call_id=tool_call.id,
                            tool_name=tool_call.tool_name,
                            result=llm.ToolResult(data=result, error="error" in result),
                        )
                    )

            if not chat_log.unresponded_tool_results:
                return provider_runs

        LOGGER.error("Tool-call loop exceeded %d iterations", MAX_TOOL_ITERATIONS)
        error_content = conversation.AssistantContent(
            agent_id=self.entity_id,
            content=TOOL_LOOP_ERROR_SPEECH,
        )
        async for _tool_result in chat_log.async_add_assistant_content(error_content):
            pass
        return provider_runs

    def _policy_block(
        self,
        tool_calls: list[llm.ToolInput],
        user_text: str,
        route_decision: RouteDecision,
    ) -> tuple[str, dict[str, Any]] | None:
        """Return a spoken block prompt if any tool call violates policy."""
        for tool_call in tool_calls:
            decision = validate_tool_call(tool_call, user_text, route_decision)
            if decision.allowed:
                continue
            LOGGER.info(
                "Tool call blocked by policy name=%s reason=%s",
                tool_call.tool_name,
                decision.reason,
            )
            attrs = {
                "tool": tool_call.tool_name,
                "blocked_reason": decision.reason,
                "spoken_prompt": decision.spoken_prompt or "",
                "interaction_state": interaction_state_for_policy_block(
                    decision.reason,
                    decision.metadata,
                ),
                **decision.metadata,
            }
            return decision.spoken_prompt or "当前不能执行这个请求。", attrs
        return None


class _StreamSpeechSanitizer:
    """Incremental speech-safe sanitizer for streamed assistant tokens."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk
        # Hold up to 24 trailing chars if an opening '<tool_call' or '**' split is in flight
        if "<" in self._buf and ">" not in self._buf.rsplit("<", 1)[-1]:
            return ""
        if self._buf.endswith(("*", "_", "`", "#")):
            return ""
        out = self._sanitize(self._buf)
        self._buf = ""
        return out

    def flush(self) -> str:
        if not self._buf:
            return ""
        out = self._sanitize(self._buf)
        self._buf = ""
        return out

    @staticmethod
    def _sanitize(text: str) -> str:
        cleaned = _strip_inline_tool_syntax(text)
        cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
        if "#" in cleaned:
            cleaned = "\n".join(
                line.lstrip("# ").rstrip() if line.lstrip().startswith("#") else line
                for line in cleaned.splitlines()
            )
        return cleaned


def _route_trace(
    route: ModelRoute,
    provider_runs: list[dict[str, Any]] | None = None,
    route_decision: RouteDecision | None = None,
) -> dict[str, Any]:
    """Return route metadata safe for diagnostic traces."""
    provider_runs = provider_runs or []
    last_provider = provider_runs[-1]["provider"] if provider_runs else None
    trace = {
        "kind": route.kind,
        "model": route.model,
        "max_tokens": route.max_tokens,
        "timeout_s": route.timeout_s,
        "async_deep_task": route.async_deep_task,
        "provider": last_provider,
        "provider_runs": provider_runs,
        "provider_attempts": [
            {
                **attempt,
                "iteration": run.get("iteration"),
            }
            for run in provider_runs
            for attempt in run.get("attempts", [])
            if isinstance(attempt, dict)
        ],
    }
    if route_decision is not None:
        trace["route_decision"] = route_decision.as_dict()
    return trace


def _output_repair_route(route: ModelRoute) -> ModelRoute:
    """Return a bounded non-tool route for repairing unsafe final speech."""
    return ModelRoute(
        kind=route.kind,
        model=route.model,
        max_tokens=min(route.max_tokens, OUTPUT_REPAIR_MAX_TOKENS),
        timeout_s=min(route.timeout_s, OUTPUT_REPAIR_TIMEOUT_S),
        extra_body=route.extra_body,
        async_deep_task=False,
    )


def _output_contract_repair_messages(
    user_text: str,
    content: list[conversation.Content],
    unsafe_reason: str,
    unsafe_text: str,
) -> list[dict[str, Any]]:
    """Build a compact, tool-free repair prompt for unsafe spoken output."""
    current_turn = _current_turn_content(content, user_text)
    tool_events = _tool_events_from_content(content, user_text)
    tool_context = _truncate_for_prompt(
        json_dumps(tool_events) if tool_events else "[]",
        OUTPUT_REPAIR_CONTEXT_CHARS,
    )
    safe_failure = output_contract_error_speech(unsafe_reason, retry_failed=True)
    user_message = "\n".join(
        [
            f"用户原话: {user_text}",
            f"失败原因: {output_contract_reason_label(unsafe_reason)}",
            f"安全失败播报: {safe_failure}",
            f"本轮工具结果摘要: {tool_context}",
            "被拦截的输出片段:",
            _truncate_for_prompt(unsafe_text, OUTPUT_REPAIR_UNSAFE_CHARS),
            "",
            (
                "请重新生成可直接播报的最终答案。"
                f"如果无法根据这些信息可靠回答，只能输出: {safe_failure}"
            ),
        ]
    )
    return [
        {"role": "system", "content": OUTPUT_CONTRACT_REPAIR_CONTRACT},
        {
            "role": "system",
            "content": f"Current turn content items: {len(current_turn)}",
        },
        {"role": "user", "content": user_message},
    ]


def _truncate_for_prompt(text: str, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return f"{value[: max(0, limit - 1)].rstrip()}…"


def _local_route_trace(
    kind: str,
    model: str,
    first_response: FirstResponseDecision,
    route_decision: RouteDecision,
) -> dict[str, Any]:
    """Return trace metadata for local capability routes."""
    clarification = route_decision.next_action in {
        "ask_confirmation",
        "ask_location_permission",
        "clarify",
    }
    return {
        "kind": kind,
        "model": model,
        "max_tokens": 0,
        "timeout_s": 0,
        "async_deep_task": False,
        "first_response": first_response.as_dict(),
        "route_decision": route_decision.as_dict(),
        "terminal_outcome": "clarify" if clarification else "complete",
        "outcome_verdict": {
            "answerable": not clarification,
            "reason": "clarification_required" if clarification else "completed",
        },
    }


def _trace_status(assistant_text: str) -> str:
    """Classify the completed turn for trace filtering."""
    if assistant_text in {
        GATEWAY_ERROR_SPEECH,
        TOOL_LOOP_ERROR_SPEECH,
        TOOL_LOOP_GUARD_SPEECH,
    }:
        return "error"
    if assistant_text == DEEP_TASK_ACK_SPEECH:
        return "queued"
    return "complete"


def _empty_response_fallback(first_response: FirstResponseDecision) -> str:
    """Return a short safe fallback for task types that must not go silent."""
    if first_response.task_type in {"weather_query", "outdoor_current_weather_query"}:
        return WEATHER_CONTEXT_FALLBACK_SPEECH
    if first_response.task_type in {
        "home_state",
        "indoor_environment_query",
        "home_temperature_summary",
    }:
        return HOME_STATE_FALLBACK_SPEECH
    if first_response.task_type == "high_risk":
        return first_response.spoken_hint or HIGH_RISK_FALLBACK_SPEECH
    return ""


async def _async_grounding_for_turn(
    _runtime: LLMGatewayRuntimeData,
    _options: dict[str, Any],
    user_text: str,
    assistant_text: str,
    content: list[conversation.Content],
) -> GroundingResult:
    """Run cheap source grounding on the voice critical path."""
    search_results = _search_results_from_content(
        _current_turn_content(content, user_text)
    )
    return initial_grounding_result(user_text, assistant_text, search_results)


def _search_results_from_content(
    content: list[conversation.Content],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in content:
        if item.role != "tool_result" or item.tool_name != SEARCH_TOOL_NAME:
            continue
        result = item.result.data
        if isinstance(result, dict):
            results.append(result)
    return results


def _tool_events_from_content(
    content: list[conversation.Content],
    user_text: str = "",
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in _current_turn_content(content, user_text):
        if item.role == "assistant":
            events.extend(
                [
                    {
                        "phase": "call",
                        "tool_call_id": call.id,
                        "name": call.tool_name,
                        "external": bool(getattr(call, "external", False)),
                        "args": call.tool_args,
                    }
                    for call in item.tool_calls or []
                ]
            )
        elif item.role == "tool_result":
            result = item.result.data if isinstance(item.result.data, dict) else {}
            events.append(
                {
                    "phase": "result",
                    "tool_call_id": item.tool_call_id,
                    "name": item.tool_name,
                    "status": "error"
                    if item.result.error or "error" in result
                    else "ok",
                    "error": str(result.get("error") or ""),
                    "result": result,
                }
            )
    return events


def _current_turn_content(
    content: list[conversation.Content],
    user_text: str,
) -> list[conversation.Content]:
    """Return chat-log content belonging to the current user turn."""
    if not user_text:
        return content
    for index in range(len(content) - 1, -1, -1):
        item = content[index]
        if item.role == "user" and item.content == user_text:
            return content[index:]
    return content


def _insert_system_once(
    content: list[conversation.Content],
    text: str,
    *,
    index: int,
) -> None:
    """Insert a system prompt only if the same text is not already present."""
    if any(item.role == "system" and item.content == text for item in content):
        return
    content.insert(index, conversation.SystemContent(content=text))
