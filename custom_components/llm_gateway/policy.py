"""Policy decisions for tool use and web search."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING, Any

from .capabilities import RouteDecision, decide_route
from .genui_tools import GENUI_TOOL_NAME
from .ha_tool_names import canonical_ha_tool_name
from .household_mode import HOUSEHOLD_MODE_TOOL_NAME
from .intercom_tools import INTERCOM_TOOL_NAME
from .roommind_tools import ROOMMIND_CONTROL_TOOL_NAME, ROOMMIND_STATUS_TOOL_NAME
from .timer_tools import TIMER_TOOL_NAME
from .todo_tools import (
    TODO_ADD_TOOL_NAME,
    TODO_COMPLETE_TOOL_NAME,
    TODO_GET_TOOL_NAME,
    TODO_REMOVE_TOOL_NAME,
)

if TYPE_CHECKING:
    from homeassistant.helpers import llm

_ROOMMIND_RELEVANT_RE = re.compile(
    r"(roommind|自动温控|智能温控|智能调温|自动调温|全局温控|全屋温控|温控|"
    r"空调|暖气|地暖|冷气|制冷|制热|除湿|新风|通风|风扇|循环扇|加湿|"
    r"太热|太冷|闷热|降温|升温|温度|湿度|舒适|度假模式|"
    r"climate|thermostat|hvac|room\s*temp|cooling|heating|airflow|"
    r"too\s+(?:hot|cold|warm|humid))",
    re.IGNORECASE,
)
_HOUSEHOLD_MODE_RELEVANT_RE = re.compile(
    r"(离家|回家|睡眠|晚安|影院|会客|访客|安静|勿扰|场景|模式|"
    r"away\s+mode|sleep\s+mode|guest\s+mode|home\s+mode|quiet\s+mode)",
    re.IGNORECASE,
)
_GENUI_RELEVANT_RE = re.compile(
    r"(卡片|屏幕|显示|展示|看看|列表|清单|图表|详情|"
    r"card|screen|display|show\s+me|chart|dashboard)",
    re.IGNORECASE,
)

HIGH_RISK_DOMAINS = {
    "lock",
    "alarm_control_panel",
    "cover",
    "valve",
}
HIGH_RISK_KEYWORDS = (
    "门锁",
    "锁",
    "报警",
    "警报",
    "车库门",
    "卷帘门",
    "门禁",
    "热水器",
    "取暖器",
    "烤箱",
    "炉灶",
    "全屋",
)
CONFIRMATION_KEYWORDS = ("确认", "确定", "是的", "对", "执行", "打开吧", "关掉吧")


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Result of policy validation."""

    allowed: bool
    reason: str = "allowed"
    spoken_prompt: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def should_allow_search(
    text: str,
    route_decision: RouteDecision | None = None,
) -> bool:
    """Return whether the assistant may use web search for this user turn."""
    route = route_decision or decide_route(text)
    return "search_web" in route.allowed_tools and not route.missing_requirements


def should_force_search_in_voice_path(
    text: str,
    route_decision: RouteDecision | None = None,
) -> bool:
    """Request search first when the committed route selects that operation."""
    route = route_decision or decide_route(text)
    return route.next_action == "search" and should_allow_search(text, route)


def effective_allowed_tools(
    route_decision: RouteDecision,
    user_text: str = "",
) -> frozenset[str]:
    """Return the canonical allowed tool set shared by visibility and policy checks."""
    allowed = set(route_decision.allowed_tools)
    forbidden = set(getattr(route_decision, "forbidden_tools", ()) or ())
    metadata = getattr(route_decision, "metadata", None) or {}
    domain = str(metadata.get("domain") or "").lower()
    matched_cap = str(getattr(route_decision, "matched_capability", "") or "").lower()
    control_scope = str(metadata.get("control_scope") or "").lower()

    is_roommind_relevant = (
        domain in {"climate", "fan", "humidifier"}
        or route_decision.task_type
        in {"indoor_environment_query", "home_temperature_summary"}
        or "roommind" in matched_cap
        or "climate" in matched_cap
        or "roommind" in control_scope
        or bool(user_text and _ROOMMIND_RELEVANT_RE.search(user_text))
    )
    if (
        (is_roommind_relevant or not user_text)
        and "GetLiveContext" in allowed
        and route_decision.task_family
        in {"home_state", "home_control", "home_inventory", "home_capability"}
    ):
        allowed.add(ROOMMIND_STATUS_TOOL_NAME)
    if (
        is_roommind_relevant
        and route_decision.task_family
        in {"home_control", "home_state", "household_mode"}
        and (
            {"HassCallService", "HassTurnOn", "HassTurnOff"} & allowed
            or route_decision.requires_llm
        )
        and not ({"HassCallService", "HassTurnOn"} & forbidden)
    ):
        allowed.add(ROOMMIND_CONTROL_TOOL_NAME)

    if (
        route_decision.task_family == "household_mode"
        or (
            route_decision.task_family == "home_control"
            and bool(user_text and _HOUSEHOLD_MODE_RELEVANT_RE.search(user_text))
        )
    ) and not ({"HassCallService", "HassTurnOn"} & forbidden):
        allowed.add(HOUSEHOLD_MODE_TOOL_NAME)

    if route_decision.task_family == "list_management":
        allowed.add(TODO_GET_TOOL_NAME)
        if not ({"HassCallService", "HassTurnOn"} & forbidden):
            allowed.update(
                {TODO_ADD_TOOL_NAME, TODO_COMPLETE_TOOL_NAME, TODO_REMOVE_TOOL_NAME}
            )

    if route_decision.task_family == "timer_control":
        allowed.add(TIMER_TOOL_NAME)

    if route_decision.task_family == "intercom" and not (
        {"HassCallService"} & forbidden
    ):
        allowed.add(INTERCOM_TOOL_NAME)

    if route_decision.task_family in {"list_management", "timer_control"} or (
        route_decision.task_family
        in {"home_state", "external_current_info", "location_dependent_query"}
        and bool(user_text and _GENUI_RELEVANT_RE.search(user_text))
    ):
        allowed.add(GENUI_TOOL_NAME)

    allowed -= forbidden
    return frozenset(allowed)


def validate_tool_call(  # noqa: PLR0911
    tool_call: llm.ToolInput,
    user_text: str,
    route_decision: RouteDecision | None = None,
) -> PolicyDecision:
    """Validate a proposed tool call before execution."""
    route = route_decision or decide_route(user_text)
    if tool_call.external and tool_call.tool_name == "search_web":
        if route.missing_requirements:
            return PolicyDecision(
                allowed=False,
                reason="missing_user_slot",
                spoken_prompt=_search_block_prompt(route),
                metadata=_policy_metadata(
                    route,
                    blocked_reason="missing_user_slot",
                    policy_name="external_search_policy",
                ),
            )
        if should_allow_search(user_text, route):
            return PolicyDecision(allowed=True, metadata=_policy_metadata(route))
        return PolicyDecision(
            allowed=False,
            reason="search_forbidden",
            spoken_prompt=_search_block_prompt(route),
            metadata=_policy_metadata(
                route,
                blocked_reason="search_forbidden",
                policy_name="external_search_policy",
            ),
        )

    # Model-visible schemas are guidance, not execution authority. Validate
    # every proposed call against the canonical effective tool scope.
    allowed_tools = effective_allowed_tools(route, user_text=user_text)
    if canonical_ha_tool_name(tool_call.tool_name) not in allowed_tools:
        return PolicyDecision(
            allowed=False,
            reason="tool_not_allowed",
            spoken_prompt="这个请求不允许执行该工具。",
            metadata=_policy_metadata(
                route,
                blocked_reason="tool_not_allowed",
                policy_name="committed_tool_scope",
                effective_tools=allowed_tools,
            ),
        )

    if not _is_home_action(tool_call.tool_name):
        return PolicyDecision(
            allowed=True,
            metadata=_policy_metadata(route, effective_tools=allowed_tools),
        )

    if not _requires_confirmation(tool_call):
        return PolicyDecision(
            allowed=True,
            metadata=_policy_metadata(route, effective_tools=allowed_tools),
        )

    if _contains_confirmation(user_text):
        return PolicyDecision(allowed=True, metadata={"confirmed": True})

    target = _target_label(tool_call)
    return PolicyDecision(
        allowed=False,
        reason="confirmation_required",
        spoken_prompt=f"要操作{target}吗？请确认。",
        metadata=_policy_metadata(
            route,
            blocked_reason="confirmation_required",
            user_visible_action="ask_confirmation",
            policy_name="high_risk_confirmation",
            effective_tools=allowed_tools,
            extra={"risk": "high", "target": target},
        ),
    )


def _search_block_prompt(route: RouteDecision) -> str:
    if route.missing_requirements:
        return route.user_visible_prompt or "这个问题还缺少必要信息。"
    if route.task_family == "unknown_or_ambiguous":
        return "我还不确定你想查什么，可以换个说法吗？"
    if route.task_type == "weather_forecast_query":
        return "我现在没有可用的天气预报来源，不能直接查明天的天气。"
    return "当前不能使用搜索来回答这个问题。"


def _policy_metadata(
    route: RouteDecision,
    *,
    blocked_reason: str = "",
    user_visible_action: str = "",
    policy_name: str = "",
    effective_tools: frozenset[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "task_family": route.task_family,
        "task_type": route.task_type,
        "blocked_reason": blocked_reason,
        "user_visible_action": user_visible_action or route.next_action,
        "allowed_tools": (
            sorted(effective_tools)
            if effective_tools is not None
            else list(route.allowed_tools)
        ),
        "missing_requirements": list(route.missing_requirements),
        "policy_name": policy_name,
        **(extra or {}),
    }


def _is_home_action(tool_name: str) -> bool:
    return canonical_ha_tool_name(tool_name).startswith("Hass")


def _requires_confirmation(tool_call: llm.ToolInput) -> bool:
    args = tool_call.tool_args
    text = str(args)
    domain = str(args.get("domain") or args.get("entity_domain") or "")
    service = str(args.get("service") or "")

    if domain in HIGH_RISK_DOMAINS:
        return True
    if domain == "switch" and any(keyword in text for keyword in HIGH_RISK_KEYWORDS):
        return True
    if service in {"unlock", "open_cover", "open"}:
        return True
    return any(keyword in text for keyword in HIGH_RISK_KEYWORDS)


def _contains_confirmation(user_text: str) -> bool:
    return any(keyword in user_text for keyword in CONFIRMATION_KEYWORDS)


def _target_label(tool_call: llm.ToolInput) -> str:
    args = tool_call.tool_args
    for key in ("name", "area", "device", "entity_id", "domain"):
        if value := args.get(key):
            return str(value)
    return "这个高风险设备"
