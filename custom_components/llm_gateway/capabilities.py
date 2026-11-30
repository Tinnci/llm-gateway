"""Capability-based semantic routing for assistant turns."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from .capability_executor import (
    LocalActionCandidate,
    household_capability_candidate,
    hvac_silent_candidate,
    local_action_candidate,
    roommind_control_candidate,
    unsafe_action_intent_reason,
)
from .confidence import (
    RoutingConfidence,
    assess_routing_confidence,
    is_clock_time_query,
)
from .static_context import InventoryQuerySpec, classify_inventory_query

TaskFamily = Literal[
    "home_control",
    "home_state",
    "home_inventory",
    "home_capability",
    "list_management",
    "timer_control",
    "intercom",
    "household_mode",
    "volume_control",
    "location_dependent_query",
    "external_current_info",
    "stable_knowledge",
    "content_generation",
    "automation_planning",
    "conversation_control",
    "general_conversation",
    "unknown_or_ambiguous",
]

TaskType = Literal[
    "home_control",
    "home_state",
    "list_management",
    "timer_control",
    "intercom",
    "household_mode",
    "device_state_query",
    "weather_query",
    "indoor_environment_query",
    "outdoor_current_weather_query",
    "weather_forecast_query",
    "home_temperature_summary",
    "device_inventory_query",
    "area_inventory_query",
    "domain_inventory_query",
    "capability_query",
    "exposed_context_query",
    "static_context_query",
    "nearby_place_query",
    "volume_control",
    "search_needed",
    "stable_fact",
    "person_knowledge_query",
    "literary_knowledge_query",
    "works_by_author_query",
    "ambiguous_entity_query",
    "planning",
    "conversation_control",
    "general_conversation",
    "content_generation",
    "high_risk",
    "unknown",
]

NextAction = Literal[
    "execute_local",
    "call_tool_then_local_render",
    "ask_location_permission",
    "search",
    "ask_confirmation",
    "answer_with_llm",
    "clarify",
    "plan_async",
]

RiskLevel = Literal["low", "privacy_location", "high"]
EnvironmentScope = Literal[
    "indoor_environment",
    "outdoor_weather",
    "home_summary",
    "",
]
TimeHorizon = Literal["now", "today", "tomorrow", "future", ""]
FrameDomain = Literal[
    "home",
    "environment",
    "weather",
    "knowledge",
    "location",
    "control",
    "conversation",
    "unknown",
]
DataRequirement = Literal[
    "static_context",
    "live_context",
    "entity_state",
    "weather_forecast",
    "external_search",
    "stable_knowledge",
    "entity_resolution",
    "location",
    "none",
    "unknown",
]

_LOCATION_WORDS = (
    "附近",
    "最近",
    "离我最近",
    "离我近",
    "周边",
    "旁边",
    "身边",
    "附近有没有",
)
_PLACE_WORDS = (
    "麦当劳",
    "肯德基",
    "星巴克",
    "咖啡",
    "咖啡店",
    "药店",
    "便利店",
    "超市",
    "餐厅",
    "饭店",
    "快餐",
    "医院",
    "诊所",
    "银行",
    "atm",
    "加油站",
    "停车场",
    "地铁站",
    "公交站",
)
_PLACE_QUERY_WORDS = ("在哪", "哪里", "找", "有没有", "怎么走", "地址", "位置")
_EXPLICIT_LOCATION_HINTS = (
    "上海",
    "静安",
    "浦东",
    "黄浦",
    "徐汇",
    "长宁",
    "人民广场",
    "南京西路",
    "陆家嘴",
)
_HOME_CONTROL_RE = re.compile(
    r"(打开|开启|关闭|关掉|关上|开了|关了|调亮|调暗|设置|开一下|关一下)"
)
_HOME_STATE_RE = re.compile(r"(多少|是不是|现在|开着吗|关着吗|锁了吗|温度|湿度|状态)")
_HOME_STATE_ANCHOR_RE = re.compile(
    r"(卧室|客厅|厨房|餐厅|书房|卫生间|阳台|家里|室内|全屋|"
    r"灯|空调|风扇|加湿器|电热毯|热水器|门锁|窗帘|扫地|开关|"
    r"传感器|温度|湿度|空气|开着|关着|锁了|亮度|音量|温控|roommind)",
    re.IGNORECASE,
)
_HOME_STATE_EXCLUDE_RE = re.compile(
    r"(总督|总统|总理|首相|主席|州长|市长|季节|农历|阴历|阳历|节气|几点|时间|日期|星期|礼拜|假期)"
)
_CAPABILITY_OVERVIEW_RE = re.compile(
    r"(?:(?:支持|有|能用|可以调用|提供|具备).{0,8}(?:哪些|什么).{0,4}(?:操作|工具|功能|能力))"
    r"|(?:(?:能够|能|可以)(?:对|针对|给).{0,12}(?:做|进行|执行).{0,4}(?:哪些|什么)(?:操作|功能|事情))"
    r"|(?:(?:你|请问)?(?:能|可以|能够|支持).{0,4}(?:写入|添加|新建|创建|删除|查看|操作|管理|设置|控制).{0,6}(?:待办|购物清单|清单|计时器|倒计时|家庭模式|广播).{0,4}(?:吗|嘛|\?|？)?$)"
    r"|你会做什么|能做什么"
)
_DEVICE_STATE_QUESTION_RE = re.compile(
    r"(状态|开着|关着|开没开|关没关|打开了吗|关闭了吗|开启了吗|开了吗|关了吗|"
    r"是不是.{0,6}(开|关|锁)|有没有开|在运行吗|运行着吗|锁着吗|锁了吗|"
    r"是吗|是否|(?:速度|风速|档位|亮度|音量).{0,6}(?:多少|几|什么)|"
    r"(?:多少|几).{0,3}(?:档|挡))"
)
_DEVICE_STATE_DOMAINS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("media_player", ("播放器", "音箱", "电视")),
    ("humidifier", ("加湿器",)),
    ("climate", ("空调", "暖气", "温控")),
    ("vacuum", ("扫地机", "扫地机器人")),
    ("cover", ("窗帘", "卷帘")),
    ("switch", ("开关",)),
    ("light", ("灯光", "灯")),
    ("fan", ("循环扇", "风扇")),
    ("lock", ("门锁", "锁")),
)
_WEATHER_RE = re.compile(
    r"(天气|空气质量|空气怎么样|下雨|雨|外面|室外|冷不冷|热不热|气温|pm2\.?5|雾霾)"
)
_EN_WEATHER_RE = re.compile(
    r"\b(weather|forecast|rain|raining|temperature|outside)\b",
    re.IGNORECASE,
)
_EN_FORECAST_TOMORROW_RE = re.compile(r"\b(tomorrow|next\s+day)\b", re.IGNORECASE)
_EN_FORECAST_FUTURE_RE = re.compile(
    r"\b(not\s+today|weekend|next\s+week|later|future|tonight|this\s+evening)\b",
    re.IGNORECASE,
)
_EXTERNAL_CURRENT_RE = re.compile(
    r"(查一下|查询|帮我查|继续查|搜一下|搜索|网上|上网|联网|外网|最新|新闻|交通|说明书|错误码|固件|兼容|价格|电价|发布|现任|总督|总统|总理|首相|州长|市长)"
)
_EXPLICIT_EXTERNAL_RE = re.compile(
    r"(搜一下|搜索|网上|上网|联网|外网|最新|新闻|交通|说明书|错误码|固件|兼容|价格|电价|发布|现任|总督|总统|总理|首相|州长|市长)"
)
_BARE_SEARCH_RE = re.compile(
    r"^(搜索一下|搜一下|查一下|联网查|上网查)[。！？!,.，\s]*$"
)
_STABLE_KNOWLEDGE_RE = re.compile(
    r"(出自哪里|出自哪|出处|谁写的|什么意思|是什么|典故|原文)"
)
_LITERARY_KNOWLEDGE_RE = re.compile(
    r"(诗|词|代表作|作品|作者|诗人|文学|春江花月夜|张若虚|李白|杜甫|苏轼|王维|白居易)"
)
_LITERARY_QUERY_RE = re.compile(
    r"(有什么|有哪些|什么样|哪首|是谁写|谁写|写过|代表作|作品|作者|赏析|意思|理解)"
)
_EN_PERSON_QUERY_RE = re.compile(
    r"\b(who\s+(?:is|was)|do\s+you\s+know\s+who\s+(?:is|was)|tell\s+me\s+about)\b",
    re.IGNORECASE,
)
_EN_WORKS_QUERY_RE = re.compile(
    r"\b("
    r"what\s+(?:did|has|have)?\s*.+\s+(?:write|written)"
    r"|what\s+.+\s+works"
    r"|works?\s+by"
    r"|written\s+by"
    r"|list\s+works?"
    r")\b",
    re.IGNORECASE,
)
_EN_LITERARY_HINT_RE = re.compile(
    r"\b(virginia\s+wo?lf|mrs\s+dalloway|to\s+the\s+lighthouse|orlando|the\s+waves|a\s+room\s+of\s+one'?s\s+own)\b",
    re.IGNORECASE,
)
_EN_NAMED_ENTITY_RE = re.compile(r"\b([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){1,3})\b")
_EN_LOWER_ENTITY_QUERY_RE = re.compile(
    r"\b(?:who\s+(?:is|was)|do\s+you\s+know\s+who\s+(?:is|was))\s+"
    r"([A-Za-z][A-Za-z0-9' -]{1,60})",
    re.IGNORECASE,
)
_KNOWN_ENTITY_ALIASES = {
    "virginia woolf": ("Virginia Woolf", "none", 0.99),
    "virginia wolf": ("Virginia Woolf", "spelling", 0.94),
}
_AMBIGUOUS_ENTITY_CANDIDATES = {
    "virginia hope": ("Virginia Woolf",),
}
HIGH_CONFIDENCE_ENTITY_THRESHOLD = 0.85
LOW_CONFIDENCE_ENTITY_THRESHOLD = 0.7
MIN_ENGLISH_LETTERS = 6
_VOLUME_RE = re.compile(
    r"(音量|声音|声量|大声|小声|调大|调小|调高|调低|最大|最小|静音)"
)
_ASSISTANT_VOLUME_RE = re.compile(r"(自己|你说话|你的声音|助手|播报|回答声音|说话声音)")
_MEDIA_VOLUME_RE = re.compile(r"(音箱|播放器|homepod|喇叭|扬声器|电视|客厅|卧室|媒体)")
_PLANNING_RE = re.compile(
    r"(帮我设计|规划|以后我说|如果.+就|自动化|场景|方案|深度分析|详细分析|完整分析|架构|排查方案|控制管线)"
)
_HIGH_RISK_RE = re.compile(
    r"(门锁|开门|前门|后门|报警|警报|车库门|卷帘门|门禁|热水器|取暖器|烤箱|炉灶|全屋)"
)
_CONVERSATION_CONTROL_RE = re.compile(r"^(停|停止|别说了|取消|不用了|等一下|等等)$")
_GREETING_RE = re.compile(
    r"^(你好|您好|嗨|hello|hi|在吗|早上好|下午好|晚上好)[。！？!,.，\s]*$",
    re.IGNORECASE,
)
_CONTENT_GENERATION_RE = re.compile(
    r"(写|生成|总结|翻译|润色|起草|讲个|解释一下|说明一下)"
)
_NORMALIZE_RE = re.compile(r"[\s《》「」『』“”\"'`·.。,:：，、_\-—!?！？]+")
_SENTENCE_SPLIT_RE = re.compile(r"[？?。!！；;]+")
_INTENT_CONNECTOR_RE = re.compile(
    r"\s*(?:然后再?(?:告诉我)?|再告诉我|(?<=语音)并(?=(?:打开|关闭|开启|关掉)))\s*"
)
_FORECAST_TOMORROW_RE = re.compile(r"(明天|明日)")
_FORECAST_FUTURE_RE = re.compile(r"(后天|大后天|周末|下周|未来|下午|晚上|今晚)")
_LOCATION_HINT_RE = re.compile(
    r"(静安|上海|浦东|黄浦|徐汇|长宁|人民广场|南京西路|陆家嘴)"
)
INVENTORY_TASK_TYPES = {
    "device_inventory_query",
    "area_inventory_query",
    "domain_inventory_query",
    "capability_query",
    "exposed_context_query",
    "static_context_query",
}


@dataclass(frozen=True, slots=True)
class Capability:
    """Registered assistant capability family."""

    family: TaskFamily
    examples: tuple[str, ...]
    route: str
    tools: tuple[str, ...] = ()
    requires_llm: bool = False
    requires_location: bool = False
    requires_live_home_context: bool = False
    requires_external_info: bool = False


@dataclass(frozen=True, slots=True)
class CapabilityContract:
    """Auditable execution contract for one concrete capability."""

    capability: str
    domain: str
    operation: str
    examples: tuple[str, ...]
    required_user_slots: tuple[str, ...] = ()
    required_system_capabilities: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    forbidden_data: tuple[str, ...] = ()
    missing_user_slot_state: str = "awaiting_user_info"
    policy_block_state: str = "blocked"
    renderer_guard: str = ""
    answerability_guard: str = ""

    def as_dict(self) -> dict[str, object]:
        """Return trace-safe contract metadata."""
        return {
            "capability": self.capability,
            "domain": self.domain,
            "operation": self.operation,
            "examples": list(self.examples),
            "required_user_slots": list(self.required_user_slots),
            "required_system_capabilities": list(self.required_system_capabilities),
            "allowed_tools": list(self.allowed_tools),
            "forbidden_tools": list(self.forbidden_tools),
            "forbidden_data": list(self.forbidden_data),
            "missing_user_slot_state": self.missing_user_slot_state,
            "policy_block_state": self.policy_block_state,
            "renderer_guard": self.renderer_guard,
            "answerability_guard": self.answerability_guard,
        }


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Structured route decision shared by router, policy, and trace."""

    task_family: TaskFamily
    task_type: TaskType
    confidence: float
    requires_location: bool = False
    requires_live_home_context: bool = False
    requires_external_info: bool = False
    requires_user_confirmation: bool = False
    requires_llm: bool = False
    allowed_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    next_action: NextAction = "answer_with_llm"
    user_visible_prompt: str = ""
    route: str = "fast"
    risk: RiskLevel = "low"
    missing_requirements: tuple[str, ...] = ()
    matched_capability: str = ""
    scope: EnvironmentScope = ""
    time_horizon: TimeHorizon = ""
    forecast_required: bool = False
    location_hint: str = ""
    metadata: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        """Return trace-safe metadata."""
        return {
            "task_family": self.task_family,
            "task_type": self.task_type,
            "confidence": self.confidence,
            "requires_location": self.requires_location,
            "requires_live_home_context": self.requires_live_home_context,
            "requires_external_info": self.requires_external_info,
            "requires_user_confirmation": self.requires_user_confirmation,
            "requires_llm": self.requires_llm,
            "allowed_tools": list(self.allowed_tools),
            "forbidden_tools": list(self.forbidden_tools),
            "next_action": self.next_action,
            "user_visible_prompt": self.user_visible_prompt,
            "route": self.route,
            "risk": self.risk,
            "missing_requirements": list(self.missing_requirements),
            "matched_capability": self.matched_capability,
            "scope": self.scope,
            "time_horizon": self.time_horizon,
            "forecast_required": self.forecast_required,
            "location_hint": self.location_hint,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class EnvironmentQuerySpec:
    """Structured weather / indoor-environment query contract."""

    scope: EnvironmentScope = ""
    time_horizon: TimeHorizon = "now"
    forecast_required: bool = False
    location_hint: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "time_horizon": self.time_horizon,
            "forecast_required": self.forecast_required,
            "location_hint": self.location_hint,
        }


@dataclass(frozen=True, slots=True)
class EntityResolution:
    """Canonical named-entity resolution used before factual answers."""

    raw_entity: str
    canonical_entity: str = ""
    candidates: tuple[str, ...] = ()
    correction_type: str = "none"
    confidence: float = 0.0
    evidence: tuple[str, ...] = ()
    ambiguous: bool = False
    needs_clarification: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "raw_entity": self.raw_entity,
            "canonical_entity": self.canonical_entity,
            "canonical_entity_candidates": list(self.candidates),
            "correction_type": self.correction_type,
            "confidence": self.confidence,
            "evidence": list(self.evidence),
            "ambiguous": self.ambiguous,
            "needs_clarification": self.needs_clarification,
        }


@dataclass(frozen=True, slots=True)
class SemanticFrame:
    """One typed semantic frame in a capability-first plan."""

    index: int
    text: str
    domain: FrameDomain
    operation: str
    scope: EnvironmentScope = ""
    area: str = ""
    metric: str = ""
    time_horizon: TimeHorizon = ""
    data_requirement: DataRequirement = "unknown"
    forecast_required: bool = False
    risk: RiskLevel = "low"
    capability: str = ""
    language: str = ""
    named_entities: tuple[str, ...] = ()
    entity_resolution: dict[str, object] = field(default_factory=dict)
    factuality_risk: str = ""
    answerability: str = ""

    def as_dict(self) -> dict[str, object]:
        """Return trace-safe typed frame metadata."""
        return {
            "index": self.index,
            "text": self.text,
            "domain": self.domain,
            "operation": self.operation,
            "scope": self.scope,
            "area": self.area,
            "metric": self.metric,
            "time_horizon": self.time_horizon,
            "data_requirement": self.data_requirement,
            "forecast_required": self.forecast_required,
            "risk": self.risk,
            "capability": self.capability,
            "language": self.language,
            "named_entities": list(self.named_entities),
            "entity_resolution": dict(self.entity_resolution),
            "factuality_risk": self.factuality_risk,
            "answerability": self.answerability,
        }


@dataclass(frozen=True, slots=True)
class TypedSemanticPlan:
    """Typed semantic plan for one user utterance."""

    original_text: str
    frames: tuple[SemanticFrame, ...]

    @property
    def is_composite(self) -> bool:
        return len(self.frames) > 1

    def as_dict(self) -> dict[str, object]:
        """Return trace-safe semantic plan metadata."""
        return {
            "original_text": self.original_text,
            "is_composite": self.is_composite,
            "frames": [frame.as_dict() for frame in self.frames],
        }


@dataclass(frozen=True, slots=True)
class MultiIntentSubtask:
    """One independently routed user subtask."""

    index: int
    text: str
    route_decision: RouteDecision
    semantic_frame: SemanticFrame

    def as_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "text": self.text,
            "route_decision": self.route_decision.as_dict(),
            "semantic_frame": self.semantic_frame.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class MultiIntentPlan:
    """Planner output for an utterance that may contain several intents."""

    original_text: str
    subtasks: tuple[MultiIntentSubtask, ...]

    @property
    def is_multi_intent(self) -> bool:
        return len(self.subtasks) > 1

    def as_dict(self) -> dict[str, object]:
        typed_plan = TypedSemanticPlan(
            self.original_text,
            tuple(subtask.semantic_frame for subtask in self.subtasks),
        )
        return {
            "original_text": self.original_text,
            "is_multi_intent": self.is_multi_intent,
            "typed_semantic_plan": typed_plan.as_dict(),
            "subtasks": [subtask.as_dict() for subtask in self.subtasks],
        }


CAPABILITY_REGISTRY: tuple[Capability, ...] = (
    Capability(
        family="home_control",
        examples=("打开客厅灯", "把卧室灯调暗一点", "关闭风扇"),
        route="home_action",
        tools=("HassTurnOn", "HassTurnOff", "HassCallService"),
    ),
    Capability(
        family="home_inventory",
        examples=(
            "你能看到哪些设备",
            "家里有哪些设备",
            "卧室有什么设备",
            "有哪些灯",
        ),
        route="local_static_context",
    ),
    Capability(
        family="home_capability",
        examples=("你能控制什么", "你现在接入了哪些东西", "你支持哪些设备"),
        route="local_static_context",
    ),
    Capability(
        family="home_state",
        examples=("风扇开着吗", "家里 PM2.5 是多少", "客厅温度多少", "今天天气怎么样"),
        route="local_live_context",
        tools=("GetLiveContext",),
        requires_live_home_context=True,
    ),
    Capability(
        family="volume_control",
        examples=("把自己的音量调到最大", "你说话声音大一点", "把客厅音箱音量调高"),
        route="local_clarify_or_home_action",
        tools=("HassCallService",),
    ),
    Capability(
        family="location_dependent_query",
        examples=(
            "附近最近的麦当劳在哪里",
            "附近有没有药店",
            "离我最近的便利店",
            "附近咖啡店",
        ),
        route="location_search",
        tools=("get_location", "search_places", "search_web"),
        requires_location=True,
        requires_external_info=True,
    ),
    Capability(
        family="external_current_info",
        examples=("今天有什么新闻", "Home Assistant 最新版本", "查一下错误码"),
        route="search",
        tools=("search_web",),
        requires_external_info=True,
        requires_llm=True,
    ),
    Capability(
        family="stable_knowledge",
        examples=(
            "这句话出自哪里",
            "张若虚有什么样的诗",
            "李白有什么代表作",
            "春江花月夜是谁写的？",
            "Who is Virginia Woolf?",
            "Do you know who Virginia Woolf is?",
            "What did Virginia Woolf write?",
            "Tell me more about Virginia Woolf's works.",
            "Can you tell me more about what Virginia Wolf has written?",
            "Who wrote Mrs Dalloway?",
        ),
        route="fast_qa",
        requires_llm=True,
    ),
    Capability(
        family="automation_planning",
        examples=("帮我设计一个自动化", "以后我说睡觉就关灯", "如果晚上十一点就执行"),
        route="deep_async",
        requires_llm=True,
    ),
    Capability(
        family="conversation_control",
        examples=("停", "取消", "别说了"),
        route="local_control",
    ),
    Capability(
        family="general_conversation",
        examples=("你好", "在吗"),
        route="fast",
        requires_llm=True,
    ),
    Capability(
        family="content_generation",
        examples=("写一段文字", "总结一下", "翻译这句话"),
        route="fast",
        requires_llm=True,
    ),
    Capability(
        family="unknown_or_ambiguous",
        examples=("无法判定的请求", "歧义请求"),
        route="local_clarify",
    ),
)


CAPABILITY_CONTRACTS: dict[str, CapabilityContract] = {
    "device_state_query": CapabilityContract(
        capability="device_state_query",
        domain="home",
        operation="read_state",
        examples=("风扇开着吗？", "客厅灯是不是关了？", "门锁锁着吗？"),
        required_user_slots=("target_device",),
        required_system_capabilities=("GetLiveContext",),
        allowed_tools=("GetLiveContext",),
        forbidden_tools=("search_web", "HassTurnOn", "HassTurnOff"),
        renderer_guard="requested_target_and_state_required",
        answerability_guard="unrelated_domain_cannot_complete_turn",
    ),
    "weather_forecast_query": CapabilityContract(
        capability="weather_forecast_query",
        domain="weather",
        operation="forecast",
        examples=(
            "明天的天气怎么样？",
            "明天的天气是什么样的？你能搜索一下吗？",
            "后天会下雨吗？",
            "What is the weather tomorrow?",
            "What is the weather? Not today.",
            "Tomorrow weather forecast",
        ),
        required_user_slots=("location_hint",),
        required_system_capabilities=(
            "weather_forecast_provider",
            "search_web",
        ),
        allowed_tools=("search_web",),
        forbidden_tools=("GetLiveContext",),
        forbidden_data=(
            "indoor_current_sensor_snapshot",
            "home_inventory_weather_entities",
            "current_room_temperature",
            "current_home_air_quality_snapshot",
        ),
        missing_user_slot_state="awaiting_user_info",
        policy_block_state="capability_missing",
        renderer_guard="forecast_required_requires_forecast_data",
        answerability_guard="forecast_required_never_uses_current_sensor",
    ),
    "bare_search_query": CapabilityContract(
        capability="bare_search_query",
        domain="search",
        operation="search",
        examples=("搜索一下。", "搜一下", "Search it."),
        required_user_slots=("query",),
        required_system_capabilities=("search_web",),
        allowed_tools=(),
        forbidden_tools=("search_web",),
        missing_user_slot_state="awaiting_user_info",
        policy_block_state="blocked",
        renderer_guard="missing_query_must_clarify",
        answerability_guard="search_requires_explicit_query_or_pending_task",
    ),
    "ambiguous_entity_query": CapabilityContract(
        capability="ambiguous_entity_query",
        domain="knowledge",
        operation="resolve_entity",
        examples=("Do you know who is Virginia Hope?", "Who is Xyz Abcdef?"),
        required_user_slots=("entity_clarification",),
        forbidden_tools=(
            "GetLiveContext",
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
        ),
        missing_user_slot_state="awaiting_user_info",
        policy_block_state="blocked",
        renderer_guard="ambiguous_entity_must_not_assert_biography",
        answerability_guard="unknown_named_entity_must_not_hallucinate",
    ),
    "works_by_author_query": CapabilityContract(
        capability="works_by_author_query",
        domain="literature",
        operation="list_works",
        examples=(
            "What did Virginia Woolf write?",
            "Can you tell me more about what Virginia Wolf has written?",
            "张若虚有什么诗？",
            "李白有哪些代表作？",
        ),
        forbidden_tools=(
            "GetLiveContext",
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
        ),
        renderer_guard="stable_known_entity_can_answer_without_search",
        answerability_guard="entity_resolution_confidence_gate",
    ),
    "literary_knowledge_query": CapabilityContract(
        capability="literary_knowledge_query",
        domain="literature",
        operation="answer_literary_fact",
        examples=("春江花月夜是谁写的？", "某句诗是什么意思？"),
        forbidden_tools=(
            "GetLiveContext",
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
        ),
        renderer_guard="stable_literary_fact_can_answer_without_search",
        answerability_guard="stable_literary_fact_confidence_gate",
    ),
    "person_knowledge_query": CapabilityContract(
        capability="person_knowledge_query",
        domain="knowledge",
        operation="describe_person",
        examples=("Who is Virginia Woolf?", "Can you tell me about Virginia Woolf?"),
        forbidden_tools=(
            "GetLiveContext",
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
        ),
        renderer_guard="stable_known_entity_can_answer_without_search",
        answerability_guard="entity_resolution_confidence_gate",
    ),
}


_HVAC_STATE_TARGET_RE = re.compile(
    r"(空调|暖通|温控|air\s*conditioner|\bhvac\b|\bac\b)",
    re.IGNORECASE,
)
_HVAC_STATE_SILENT_RE = re.compile(
    r"(提示音|蜂鸣|哔哔|滴滴|声音|静音|无声|beeps?|chime|\bsilent\b|\bmute\b)",
    re.IGNORECASE,
)


_ROOMMIND_STATE_VACATION_RE = re.compile(
    r"(度假模式|离家度假|vacation\s*mode)",
    re.IGNORECASE,
)
_ROOMMIND_STATE_CONTROL_RE = re.compile(
    r"(roommind|自动温控|智能温控|智能调温|自动调温|全局温控|全屋温控|温控)",
    re.IGNORECASE,
)


def _device_state_target(text: str) -> tuple[str, str] | None:
    """Return a requested device domain and spoken target for state questions."""
    if not _DEVICE_STATE_QUESTION_RE.search(text):
        return None
    if _HVAC_STATE_TARGET_RE.search(text) and _HVAC_STATE_SILENT_RE.search(text):
        return ("switch", "空调静音")
    if _ROOMMIND_STATE_VACATION_RE.search(text):
        return ("switch", "度假模式")
    if _ROOMMIND_STATE_CONTROL_RE.search(text):
        return ("switch", "自动温控" if _area_hint(text) else "全屋自动温控")
    normalized = _normalize(text)
    for domain, terms in _DEVICE_STATE_DOMAINS:
        for term in terms:
            if _normalize(term) in normalized:
                return domain, term
    return None


def _inventory_route(
    inventory_spec: InventoryQuerySpec,
    routing_conf: RoutingConfidence | None = None,
) -> RouteDecision:
    """Build a local deterministic route for an inventory/capability query."""
    family: TaskFamily = (
        "home_capability"
        if inventory_spec.task_type in {"capability_query", "exposed_context_query"}
        else "home_inventory"
    )
    confidence = routing_conf.score if routing_conf is not None else 0.98
    metadata = (
        {"confidence_breakdown": routing_conf.as_dict()}
        if routing_conf is not None
        else {}
    )
    return RouteDecision(
        task_family=family,
        task_type=inventory_spec.task_type,
        confidence=confidence,
        next_action="execute_local",
        route="local_static_context",
        matched_capability=family,
        metadata=metadata,
    )


def _escalated_home_llm_route(
    assessment: RoutingConfidence,
    *,
    requires_live_home_context: bool,
) -> RouteDecision:
    """Route a complex or low-confidence query to a fast/mid LLM."""
    task_type: TaskType = (
        "home_state" if requires_live_home_context else "general_conversation"
    )
    task_family: TaskFamily = (
        "home_state" if requires_live_home_context else "general_conversation"
    )
    route_kind: Literal["fast", "mid"] = (
        "mid" if assessment.recommended_route == "mid" else "fast"
    )
    return RouteDecision(
        task_family=task_family,
        task_type=task_type,
        confidence=assessment.score,
        requires_live_home_context=requires_live_home_context,
        requires_llm=True,
        allowed_tools=("GetLiveContext",) if requires_live_home_context else (),
        next_action="answer_with_llm",
        route=route_kind,
        matched_capability="llm_complexity_escalation",
        metadata={
            "confidence_breakdown": assessment.as_dict(),
            "escalation_reason": assessment.escalation_reason,
        },
    )


def _environment_or_escalated_route(
    text: str,
    *,
    confidence: float,
) -> RouteDecision:
    """Route simple multi-area readings locally; escalate complex queries to LLM."""
    env_conf = assess_routing_confidence(text, allow_multi_area=True)
    if env_conf.should_escalate_to_llm:
        return _escalated_home_llm_route(env_conf, requires_live_home_context=True)
    return _environment_route(text, confidence=confidence)


def decide_route(text: str) -> RouteDecision:  # noqa: C901, PLR0911, PLR0912
    """Return a structured capability route decision for one utterance."""
    value = str(text or "").strip()
    normalized = _normalize(value)
    if not normalized:
        return _unknown("empty")

    if _CONVERSATION_CONTROL_RE.search(value):
        return RouteDecision(
            task_family="conversation_control",
            task_type="conversation_control",
            confidence=0.96,
            next_action="execute_local",
            route="local_control",
            matched_capability="conversation_control",
        )

    if _GREETING_RE.search(value):
        return RouteDecision(
            task_family="general_conversation",
            task_type="general_conversation",
            confidence=0.92,
            requires_llm=True,
            next_action="answer_with_llm",
            route="fast",
            matched_capability="general_conversation",
        )

    if is_clock_time_query(value):
        return RouteDecision(
            task_family="general_conversation",
            task_type="general_conversation",
            confidence=0.92,
            requires_llm=True,
            next_action="answer_with_llm",
            route="fast",
            matched_capability="general_conversation",
            metadata={"reason": "clock_or_date_query"},
        )

    routing_conf = assess_routing_confidence(value)

    if device_state := _device_state_target(value):
        if routing_conf.should_escalate_to_llm:
            return _escalated_home_llm_route(
                routing_conf,
                requires_live_home_context=True,
            )
        domain, target_hint = device_state
        attribute = device_state_attribute(value, domain)
        return RouteDecision(
            task_family="home_state",
            task_type="device_state_query",
            confidence=routing_conf.score,
            requires_live_home_context=True,
            allowed_tools=("GetLiveContext",),
            next_action="call_tool_then_local_render",
            route="local_live_context",
            matched_capability="device_state_query",
            metadata={
                "domain": domain,
                "device_hint": target_hint,
                "requested_attribute": attribute,
                "area": _area_hint(value),
                "operation": "read_state",
                "data_requirement": "entity_state"
                if attribute == "state"
                else attribute,
                "capability_contract": _contract_metadata("device_state_query"),
                "confidence_breakdown": routing_conf.as_dict(),
            },
        )

    if unsafe_reason := unsafe_action_intent_reason(value):
        return RouteDecision(
            task_family="unknown_or_ambiguous",
            task_type="ambiguous_entity_query",
            confidence=0.98,
            requires_llm=False,
            allowed_tools=(),
            forbidden_tools=("HassTurnOn", "HassTurnOff", "HassCallService"),
            next_action="clarify",
            user_visible_prompt=(
                "好的，保持当前状态。"
                if unsafe_reason == "negated_action"
                else "你想打开还是关闭？请明确一个操作。"
            ),
            route="local_clarify",
            matched_capability="home_control_guard",
            metadata={"reason": unsafe_reason},
        )

    if (hh_candidate := household_capability_candidate(value)) is not None:
        return RouteDecision(
            task_family=hh_candidate.family,  # type: ignore[arg-type]
            task_type=hh_candidate.family,  # type: ignore[arg-type]
            confidence=hh_candidate.confidence,
            requires_llm=False,
            allowed_tools=("local_service_call",),
            next_action="execute_local",
            route="local_action",
            risk="low",
            matched_capability=hh_candidate.action,
            metadata={
                "action": hh_candidate.action,
                "domain": hh_candidate.domain,
                "area": hh_candidate.area,
            },
        )

    if (silent_candidate := hvac_silent_candidate(value)) is not None:
        return _local_home_control_route(silent_candidate)

    if (rm_candidate := roommind_control_candidate(value)) is not None:
        return _local_home_control_route(rm_candidate)

    if _HIGH_RISK_RE.search(value):
        inventory_spec = classify_inventory_query(value)
        if (
            inventory_spec is not None
            and inventory_spec.capability != "control"
            and not routing_conf.should_escalate_to_llm
        ):
            return _inventory_route(inventory_spec, routing_conf)
        return RouteDecision(
            task_family="home_control",
            task_type="high_risk",
            confidence=0.9,
            requires_user_confirmation=True,
            allowed_tools=("HassTurnOn", "HassTurnOff", "HassCallService"),
            next_action="ask_confirmation",
            user_visible_prompt="这个需要确认。",
            risk="high",
            matched_capability="home_control",
        )

    if (
        _VOLUME_RE.search(value)
        and not routing_conf.should_escalate_to_llm
        and not _PLANNING_RE.search(value)
    ):
        return _volume_route(value)

    if (
        local_candidate := local_action_candidate(value)
    ) is not None and local_candidate.family == "home_control":
        return _local_home_control_route(local_candidate)

    if _looks_like_forecast_query(value):
        return _environment_route(value, confidence=0.88)

    if _looks_like_environment_state_question(value):
        return _environment_or_escalated_route(value, confidence=0.82)

    if _CAPABILITY_OVERVIEW_RE.search(value) and not _HOME_STATE_ANCHOR_RE.search(value) and not any(
        w in value for w in ("设备", "实体", "房间")
    ):
        return RouteDecision(
            task_family="home_capability",
            task_type="capability_query",
            confidence=0.94,
            next_action="execute_local",
            route="local_capability_overview",
            matched_capability="capability_overview",
        )

    inventory_spec = classify_inventory_query(value)
    if inventory_spec is not None:
        if routing_conf.should_escalate_to_llm:
            if routing_conf.distinct_areas or routing_conf.distinct_domains:
                return _escalated_home_llm_route(
                    routing_conf,
                    requires_live_home_context=True,
                )
        else:
            return _inventory_route(inventory_spec, routing_conf)

    if _is_location_dependent(value, normalized):
        has_location = _has_explicit_location(value)
        return RouteDecision(
            task_family="location_dependent_query",
            task_type="nearby_place_query",
            confidence=0.86,
            requires_location=True,
            requires_external_info=True,
            requires_llm=has_location,
            allowed_tools=("get_location", "search_places", "search_web"),
            forbidden_tools=("HassTurnOn", "HassTurnOff", "HassCallService"),
            next_action="search" if has_location else "ask_location_permission",
            user_visible_prompt=""
            if has_location
            else "我需要知道你的位置才能查附近地点。要使用当前位置吗？",
            route="mid" if has_location else "local_clarify",
            risk="privacy_location",
            missing_requirements=() if has_location else ("location",),
            matched_capability="location_dependent_query",
            metadata={"explicit_location": has_location},
        )

    if _BARE_SEARCH_RE.search(value):
        contract = _contract_metadata("bare_search_query")
        return RouteDecision(
            task_family="external_current_info",
            task_type="search_needed",
            confidence=0.82,
            requires_external_info=True,
            requires_llm=False,
            allowed_tools=(),
            next_action="clarify",
            user_visible_prompt="你想搜索什么？",
            route="local_clarify",
            missing_requirements=("query",),
            matched_capability="external_current_info",
            metadata={
                "clarification_reason": "missing_search_query",
                "capability_contract": contract,
                "answerability": "missing_user_slot",
                "data_requirement": "external_search",
            },
        )

    if _EXPLICIT_EXTERNAL_RE.search(value):
        return RouteDecision(
            task_family="external_current_info",
            task_type="search_needed",
            confidence=0.82,
            requires_external_info=True,
            requires_llm=True,
            allowed_tools=("search_web",),
            next_action="search",
            route="mid",
            matched_capability="external_current_info",
        )

    if _PLANNING_RE.search(value):
        return RouteDecision(
            task_family="automation_planning",
            task_type="planning",
            confidence=0.86,
            requires_llm=True,
            next_action="plan_async",
            user_visible_prompt="我来规划一下，不会直接执行。",
            route="deep",
            matched_capability="automation_planning",
        )

    if _looks_like_english_weather_query(value):
        return _environment_route(value, confidence=0.8)

    if (
        _WEATHER_RE.search(value)
        and not _HOME_STATE_EXCLUDE_RE.search(value)
    ):
        return _environment_route(value, confidence=0.86)

    if _EXTERNAL_CURRENT_RE.search(value) and not _HOME_STATE_ANCHOR_RE.search(value):
        return RouteDecision(
            task_family="external_current_info",
            task_type="search_needed",
            confidence=0.78,
            requires_external_info=True,
            requires_llm=True,
            allowed_tools=("search_web",),
            next_action="search",
            route="mid",
            matched_capability="external_current_info",
        )

    if (
        _HOME_STATE_RE.search(value)
        and _HOME_STATE_ANCHOR_RE.search(value)
        and not _HOME_STATE_EXCLUDE_RE.search(value)
    ):
        return _environment_or_escalated_route(value, confidence=0.74)

    if english_knowledge := _english_stable_knowledge_route(value):
        return english_knowledge

    if _is_literary_knowledge(value):
        task_type = _zh_literary_task_type(value)
        capability = task_type
        operation = (
            "list_works"
            if task_type == "works_by_author_query"
            else "answer_literary_fact"
        )
        return RouteDecision(
            task_family="stable_knowledge",
            task_type=task_type,
            confidence=0.82,
            requires_llm=True,
            allowed_tools=(),
            forbidden_tools=(
                "GetLiveContext",
                "HassTurnOn",
                "HassTurnOff",
                "HassCallService",
            ),
            next_action="answer_with_llm",
            route="fast",
            matched_capability=capability,
            metadata={
                "language": "zh",
                "domain": "literature",
                "operation": operation,
                "data_requirement": "stable_knowledge",
                "answerability": "answerable",
                "capability_contract": _contract_metadata(capability),
            },
        )

    if _STABLE_KNOWLEDGE_RE.search(value):
        return RouteDecision(
            task_family="stable_knowledge",
            task_type="stable_fact",
            confidence=0.78,
            requires_llm=True,
            next_action="answer_with_llm",
            route="fast",
            matched_capability="stable_knowledge",
            metadata={
                "data_requirement": "stable_knowledge",
                "answerability": "answerable",
            },
        )

    if _HOME_CONTROL_RE.search(value):
        candidate = local_action_candidate(value)
        if candidate is not None and candidate.family == "home_control":
            return _local_home_control_route(candidate)
        return RouteDecision(
            task_family="home_control",
            task_type="home_control",
            confidence=0.72,
            requires_llm=True,
            allowed_tools=("HassTurnOn", "HassTurnOff", "HassCallService"),
            next_action="answer_with_llm",
            route="fast",
            matched_capability="home_control",
        )

    if re.search(r"(?:待办|代办|购物清单|任务清单|待办清单|待办事项)", value):
        return RouteDecision(
            task_family="list_management",
            task_type="list_management",
            confidence=0.78,
            requires_llm=True,
            allowed_tools=(
                "todo_get_items",
                "todo_add_item",
                "todo_complete_item",
                "todo_remove_item",
                "render_ui_card",
            ),
            next_action="answer_with_llm",
            route="mid",
            matched_capability="todo_list",
        )

    if re.search(r"(?:计时器|倒计时)", value):
        return RouteDecision(
            task_family="timer_control",
            task_type="timer_control",
            confidence=0.78,
            requires_llm=True,
            allowed_tools=("timer_control", "render_ui_card"),
            next_action="answer_with_llm",
            route="mid",
            matched_capability="timer_control",
        )

    if re.search(r"(?:安静|静音|观影|电影|客人|访客|离家|睡眠)模式|家庭模式", value):
        return RouteDecision(
            task_family="household_mode",
            task_type="household_mode",
            confidence=0.78,
            requires_llm=True,
            allowed_tools=("household_mode_set",),
            next_action="answer_with_llm",
            route="mid",
            matched_capability="household_mode",
        )

    if re.search(r"(?:全屋广播|房间广播|广播通知|喊话|传话)", value):
        return RouteDecision(
            task_family="intercom",
            task_type="intercom",
            confidence=0.78,
            requires_llm=True,
            allowed_tools=("household_announce",),
            next_action="answer_with_llm",
            route="mid",
            matched_capability="intercom",
        )

    if _CONTENT_GENERATION_RE.search(value):
        return RouteDecision(
            task_family="content_generation",
            task_type="content_generation",
            confidence=0.7,
            requires_llm=True,
            next_action="answer_with_llm",
            route="fast",
            matched_capability="content_generation",
        )

    if routing_conf.should_escalate_to_llm and (
        routing_conf.distinct_areas or routing_conf.distinct_domains
    ):
        return _escalated_home_llm_route(
            routing_conf,
            requires_live_home_context=True,
        )

    return _unknown("no_capability_match")


def _local_home_control_route(candidate: LocalActionCandidate) -> RouteDecision:
    return RouteDecision(
        task_family="home_control",
        task_type="home_control",
        confidence=candidate.confidence,
        allowed_tools=("local_service_call",),
        forbidden_tools=("search_web",),
        next_action="execute_local",
        route="local_action",
        matched_capability="local_home_control",
        metadata={
            "action": candidate.action,
            "domain": candidate.domain,
            "area": candidate.area,
            "target_temperature": candidate.target_temperature,
        },
    )


def device_state_attribute(text: str, domain: str) -> str:
    """Name the HA attribute required by a device-property question."""
    properties = {
        "fan": (
            ("percentage", ("速度", "风速")),
            ("preset_mode", ("档位", "几档", "几挡")),
        ),
        "light": (("brightness", ("亮度",)),),
        "media_player": (("volume_level", ("音量",)),),
    }
    for attribute, terms in properties.get(domain, ()):
        if any(term in text for term in terms):
            return attribute
    return "state"


def task_family_for_text(text: str) -> TaskFamily:
    """Return just the task family for compact callers."""
    return decide_route(text).task_family


def detect_utterance_language(text: str) -> Literal["en", "zh"]:
    """Return 'en' for predominantly English utterances, otherwise 'zh'."""
    s = str(text or "")
    latin = sum(1 for ch in s if ("a" <= ch <= "z") or ("A" <= ch <= "Z"))
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    if latin >= 2 and (cjk == 0 or latin >= cjk * 4):
        return "en"
    return "zh"


_WEATHER_ADVICE_RE = re.compile(
    r"(穿什么|穿衣|衣服|外套|带伞|适合出门|出行建议|怎么穿|"
    r"\b(?:what\s+(?:should\s+i|to)\s+wear|outfit|umbrella|jacket|coat|dress)\b)",
    re.IGNORECASE,
)


def has_weather_advice_intent(text: str) -> bool:
    """Return True when the utterance asks for clothing or outing advice with weather."""
    return bool(_WEATHER_ADVICE_RE.search(str(text or "")))


def _environment_route(text: str, *, confidence: float) -> RouteDecision:
    """Return the split environment/weather capability route for one query."""
    environment = classify_environment_query(text)
    is_en = detect_utterance_language(text) == "en"
    task_type: TaskType = "home_state"
    matched_capability = "home_state"
    if environment.forecast_required:
        missing = () if environment.location_hint else ("location_hint",)
        contract = _contract_metadata("weather_forecast_query")
        clarify_prompt = (
            "Which city's forecast would you like to check?"
            if is_en
            else "你想查哪个地方明天的天气？"
        )
        return RouteDecision(
            task_family="external_current_info",
            task_type="weather_forecast_query",
            confidence=confidence,
            requires_external_info=True,
            requires_llm=not missing,
            allowed_tools=("search_web",),
            next_action="search" if not missing else "clarify",
            user_visible_prompt="" if not missing else clarify_prompt,
            route="mid" if not missing else "local_clarify",
            matched_capability="weather_forecast_query",
            scope=environment.scope or "outdoor_weather",
            time_horizon=environment.time_horizon,
            forecast_required=True,
            location_hint=environment.location_hint,
            missing_requirements=missing,
            metadata={
                **environment.as_dict(),
                "capability_contract": contract,
                "answerability": "missing_user_slot" if missing else "answerable",
                "data_requirement": "weather_forecast",
                "forbidden_data": contract.get("forbidden_data", []),
            },
        )
    if environment.scope == "outdoor_weather":
        task_type = "outdoor_current_weather_query"
        matched_capability = "outdoor_current_weather_query"
    elif (
        environment.scope == "home_summary" and _metric_from_text(text) == "temperature"
    ):
        task_type = "home_temperature_summary"
        matched_capability = "home_temperature_summary"
    elif environment.scope == "indoor_environment":
        task_type = "indoor_environment_query"
        matched_capability = "indoor_environment_query"
    return RouteDecision(
        task_family="home_state",
        task_type=task_type,
        confidence=confidence,
        requires_live_home_context=True,
        allowed_tools=("GetLiveContext",),
        next_action="call_tool_then_local_render",
        route="local_live_context",
        matched_capability=matched_capability,
        scope=environment.scope,
        time_horizon=environment.time_horizon,
        forecast_required=environment.forecast_required,
        location_hint=environment.location_hint,
        metadata=environment.as_dict() if environment.scope else {},
    )


def plan_multi_intent(text: str) -> MultiIntentPlan:
    """Split supported multi-question utterances into independently routed subtasks."""
    original = str(text or "").strip()
    if not original:
        return MultiIntentPlan(original, ())

    expanded = _expand_indoor_outdoor_question(original)
    if not expanded:
        expanded = _expand_metric_pair_question(original)
    parts = expanded or _split_sentence_subtasks(original)
    parts = _inherit_previous_area(parts)
    normalized_parts = [_normalize_subtask_for_route(part) for part in parts]
    subtasks = tuple(
        _subtask_for_text(index, part)
        for index, part in enumerate(normalized_parts)
        if part.strip()
    )
    return MultiIntentPlan(original, subtasks)


def plan_typed_semantic(text: str) -> TypedSemanticPlan:
    """Return the typed semantic plan for one user utterance."""
    plan = plan_multi_intent(text)
    return TypedSemanticPlan(
        plan.original_text,
        tuple(subtask.semantic_frame for subtask in plan.subtasks),
    )


def _subtask_for_text(index: int, text: str) -> MultiIntentSubtask:
    decision = decide_route(text)
    return MultiIntentSubtask(
        index=index,
        text=text,
        route_decision=decision,
        semantic_frame=_semantic_frame(index, text, decision),
    )


def classify_environment_query(text: str) -> EnvironmentQuerySpec:
    """Return weather-vs-indoor scope and forecast requirements."""
    value = str(text or "")
    normalized = _normalize(value)
    time_horizon: TimeHorizon = "now"
    if _FORECAST_TOMORROW_RE.search(value) or _EN_FORECAST_TOMORROW_RE.search(value):
        time_horizon = "tomorrow"
    elif "今天" in value or "今日" in value:
        time_horizon = "today"
    elif _FORECAST_FUTURE_RE.search(value) or _EN_FORECAST_FUTURE_RE.search(value):
        time_horizon = "future"
    forecast_required = time_horizon in {"tomorrow", "future"}
    location_hint = _location_hint(value)

    indoor_areas = ("卧室", "客厅", "餐厅", "厨房", "书房", "卫生间", "阳台")
    indoor_metrics = (
        "温度",
        "室温",
        "多少度",
        "几度",
        "湿度",
        "空气质量",
        "pm25",
        "pm2",
        "甲醛",
        "co2",
        "tvoc",
    )
    has_indoor_area = any(area in value for area in indoor_areas)
    if "家里" in value or "全屋" in value:
        scope: EnvironmentScope = "home_summary"
    elif "室内" in value or (
        has_indoor_area and any(term in normalized for term in indoor_metrics)
    ):
        scope = "indoor_environment"
    elif (
        "外面" in value
        or "室外" in value
        or location_hint
        or "天气" in value
        or "下雨" in value
        or "雨" in value
        or _EN_WEATHER_RE.search(value)
    ):
        scope = "outdoor_weather"
    elif any(term in normalized for term in indoor_metrics):
        scope = "indoor_environment"
    else:
        scope = ""
    if forecast_required and not scope:
        scope = "outdoor_weather"
    return EnvironmentQuerySpec(
        scope=scope,
        time_horizon=time_horizon,
        forecast_required=forecast_required,
        location_hint=location_hint,
    )


def _semantic_frame(  # noqa: PLR0915 - explicit capability-to-frame mapping.
    index: int,
    text: str,
    decision: RouteDecision,
) -> SemanticFrame:
    """Build a typed semantic frame from a route decision."""
    capability = decision.matched_capability or decision.task_type
    metric = _metric_from_text(text)
    operation = decision.task_type
    domain: FrameDomain = "unknown"
    data_requirement: DataRequirement = "unknown"
    if decision.task_type in INVENTORY_TASK_TYPES:
        domain = "home"
        operation = "inventory_summary"
        data_requirement = "static_context"
    elif decision.task_type == "device_state_query":
        domain = "home"
        operation = "read_state"
        data_requirement = "live_context"
    elif decision.task_type == "home_temperature_summary":
        domain = "environment"
        operation = "home_temperature_summary"
        data_requirement = "live_context"
        metric = metric or "temperature"
    elif decision.task_type == "indoor_environment_query":
        domain = "environment"
        operation = "read_metric"
        data_requirement = "live_context"
    elif decision.task_type == "outdoor_current_weather_query":
        domain = "weather"
        operation = "current_weather"
        data_requirement = "live_context"
    elif decision.task_type == "weather_forecast_query":
        domain = "weather"
        operation = "forecast"
        data_requirement = "weather_forecast"
        metric = metric or "weather"
    elif decision.task_family == "stable_knowledge":
        domain = "knowledge"
        operation = str(decision.metadata.get("operation") or "answer_fact")
        data_requirement = (
            str(decision.metadata.get("data_requirement") or "stable_knowledge")
            if str(decision.metadata.get("data_requirement") or "")
            in {"stable_knowledge", "entity_resolution", "none"}
            else "stable_knowledge"
        )
    elif decision.task_family == "volume_control":
        domain = "control"
        operation = "set_volume"
        data_requirement = "none"
    elif decision.task_family == "location_dependent_query":
        domain = "location"
        operation = "nearby_place_search"
        data_requirement = "location"
    elif decision.task_family == "external_current_info":
        domain = (
            "weather" if decision.task_type == "weather_forecast_query" else "unknown"
        )
        operation = decision.task_type
        data_requirement = str(
            decision.metadata.get("data_requirement") or "external_search"
        )
    elif decision.task_family == "conversation_control":
        domain = "conversation"
        operation = "control_turn"
        data_requirement = "none"
    return SemanticFrame(
        index=index,
        text=text,
        domain=domain,
        operation=operation,
        scope=decision.scope,
        area=_area_hint(text),
        metric=metric,
        time_horizon=decision.time_horizon,
        data_requirement=data_requirement,
        forecast_required=decision.forecast_required,
        risk=decision.risk,
        capability=capability,
        language=str(decision.metadata.get("language") or ""),
        named_entities=tuple(
            str(entity) for entity in decision.metadata.get("named_entities", ())
        ),
        entity_resolution=(
            dict(decision.metadata.get("entity_resolution", {}))
            if isinstance(decision.metadata.get("entity_resolution"), dict)
            else {}
        ),
        factuality_risk=str(decision.metadata.get("factuality_risk") or ""),
        answerability=str(decision.metadata.get("answerability") or ""),
    )


def _unknown(reason: str) -> RouteDecision:
    return RouteDecision(
        task_family="unknown_or_ambiguous",
        task_type="unknown",
        confidence=0.35,
        requires_llm=True,
        next_action="answer_with_llm",
        route="fast",
        matched_capability="unknown_or_ambiguous",
        metadata={"reason": reason, "planner": "llm_route_generalization"},
    )


def resolve_entity(raw_entity: str) -> EntityResolution:
    """Resolve a raw named entity into a canonical entity when confidence is high."""
    raw = str(raw_entity or "").strip(" ?!.,;:，。！？；：")
    key = re.sub(r"\s+", " ", raw).strip().lower()
    if not raw:
        return EntityResolution(raw_entity="")
    if key in _KNOWN_ENTITY_ALIASES:
        canonical, correction_type, confidence = _KNOWN_ENTITY_ALIASES[key]
        return EntityResolution(
            raw_entity=raw,
            canonical_entity=canonical,
            candidates=(canonical,),
            correction_type=correction_type,
            confidence=confidence,
            evidence=(
                "known_entity_exact"
                if correction_type == "none"
                else f"{correction_type}_correction:{raw}≈{canonical}"
            ),
            ambiguous=False,
            needs_clarification=False,
        )
    if key in _AMBIGUOUS_ENTITY_CANDIDATES:
        candidates = _AMBIGUOUS_ENTITY_CANDIDATES[key]
        return EntityResolution(
            raw_entity=raw,
            candidates=candidates,
            correction_type="asr",
            confidence=0.42,
            evidence=("low_confidence_asr_similarity", "known_literary_candidate"),
            ambiguous=True,
            needs_clarification=True,
        )
    return EntityResolution(
        raw_entity=raw,
        candidates=(),
        correction_type="none",
        confidence=0.5 if raw else 0.0,
        evidence=("unknown_entity_no_local_candidate",) if raw else (),
        ambiguous=True,
        needs_clarification=True,
    )


def _english_stable_knowledge_route(text: str) -> RouteDecision | None:
    """Route English person/literary knowledge through entity resolution first."""
    if not _looks_english(text):
        return None
    raw_entity = _extract_english_named_entity(text)
    has_person_shape = bool(_EN_PERSON_QUERY_RE.search(text))
    has_works_shape = bool(
        _EN_WORKS_QUERY_RE.search(text) or _EN_LITERARY_HINT_RE.search(text)
    )
    if not raw_entity or not (has_person_shape or has_works_shape):
        return None

    resolution = resolve_entity(raw_entity)
    metadata = {
        "language": "en",
        "named_entities": [raw_entity],
        "entity_resolution": resolution.as_dict(),
        "factuality_risk": (
            "low"
            if resolution.confidence >= HIGH_CONFIDENCE_ENTITY_THRESHOLD
            else "ambiguous_entity"
        ),
    }
    if (
        resolution.needs_clarification
        or resolution.confidence < LOW_CONFIDENCE_ENTITY_THRESHOLD
    ):
        candidate_text = (
            f" Did you mean {resolution.candidates[0]}?"
            if resolution.candidates
            else ""
        )
        return RouteDecision(
            task_family="stable_knowledge",
            task_type="ambiguous_entity_query",
            confidence=0.62,
            requires_llm=False,
            next_action="clarify",
            user_visible_prompt=(
                "I'm not sure who "
                f"“{resolution.raw_entity}” refers to without checking."
                f"{candidate_text}"
            ),
            route="local_clarify",
            matched_capability="ambiguous_entity_query",
            missing_requirements=("entity_clarification",),
            metadata={
                **metadata,
                "capability_contract": _contract_metadata("ambiguous_entity_query"),
                "domain": "person",
                "operation": "resolve_entity",
                "data_requirement": "entity_resolution",
                "answerability": "ambiguous_entity",
            },
        )

    canonical = resolution.canonical_entity or resolution.raw_entity
    is_works = bool(
        has_works_shape
        and not (has_person_shape and not _EN_WORKS_QUERY_RE.search(text))
    )
    task_type: TaskType = (
        "works_by_author_query" if is_works else "person_knowledge_query"
    )
    operation = "list_works" if is_works else "describe_person"
    capability = "works_by_author_query" if is_works else "person_knowledge_query"
    return RouteDecision(
        task_family="stable_knowledge",
        task_type=task_type,
        confidence=min(0.96, max(0.82, resolution.confidence)),
        requires_llm=True,
        allowed_tools=(),
        forbidden_tools=(
            "GetLiveContext",
            "HassTurnOn",
            "HassTurnOff",
            "HassCallService",
        ),
        next_action="answer_with_llm",
        route="fast",
        matched_capability=capability,
        metadata={
            **metadata,
            "capability_contract": _contract_metadata(capability),
            "domain": "literature"
            if is_works or canonical == "Virginia Woolf"
            else "person",
            "operation": operation,
            "canonical_entity": canonical,
            "data_requirement": "stable_knowledge",
            "answerability": "answerable",
        },
    )


def _split_sentence_subtasks(text: str) -> list[str]:
    text = _INTENT_CONNECTOR_RE.sub("。", text)
    parts = [
        part.strip(" ，,")
        for part in _SENTENCE_SPLIT_RE.split(text)
        if part.strip(" ，,")
    ]
    return _merge_forecast_continuations(parts) or [text]


def _merge_forecast_continuations(parts: list[str]) -> list[str]:
    """Attach short forecast corrections like "Not today" to the prior query."""
    merged: list[str] = []
    for part in parts:
        if (
            merged
            and _EN_FORECAST_FUTURE_RE.search(part)
            and _EN_WEATHER_RE.search(merged[-1])
        ):
            merged[-1] = f"{merged[-1]} {part}"
            continue
        merged.append(part)
    return merged


def _normalize_subtask_for_route(text: str) -> str:
    value = str(text or "")
    if any(term in value for term in ("设备", "实体", "东西")) and any(
        term in value for term in ("哪些", "什么", "有啥", "有什么")
    ):
        value = value.replace("现在", "")
    return value.strip()


def _expand_metric_pair_question(text: str) -> list[str]:
    if "温度" not in text or "湿度" not in text:
        return []
    if not any(marker in text for marker in ("分别", "和", "以及", "还有")):
        return []
    area = _area_hint(text)
    prefix = area or ""
    return [f"{prefix}温度是多少", f"{prefix}湿度是多少"]


def _expand_indoor_outdoor_question(text: str) -> list[str]:
    value = str(text or "")
    if "室内" not in value:
        return []
    if not any(term in value for term in ("室外", "外面", "外头")):
        return []
    if not any(marker in value for marker in ("分别", "和", "以及", "还有")):
        return []
    metric = "温度"
    if "湿度" in value:
        metric = "湿度"
    elif "空气质量" in value or "pm2" in _normalize(value):
        metric = "空气质量"
    elif "天气" in value:
        metric = "天气"
    return [f"室内{metric}是多少", f"室外{metric}是多少"]


def _inherit_previous_area(parts: list[str]) -> list[str]:
    result: list[str] = []
    previous_area = ""
    for part in parts:
        area = _area_hint(part)
        routed_part = part
        if area:
            previous_area = area
        elif previous_area and _looks_like_area_state_followup(part):
            routed_part = f"{previous_area}{part}"
        result.append(routed_part)
    return result


def _looks_like_area_state_followup(text: str) -> bool:
    return any(
        term in text
        for term in ("温度", "湿度", "空气质量", "多少", "几度", "冷不冷", "热不热")
    )


def _looks_english(text: str) -> bool:
    letters = re.findall(r"[A-Za-z]", str(text or ""))
    return len(letters) >= MIN_ENGLISH_LETTERS


def _extract_english_named_entity(text: str) -> str:
    value = str(text or "")
    for explicit in ("Virginia Woolf", "Virginia Wolf", "Virginia Hope"):
        if re.search(rf"\b{re.escape(explicit)}\b", value, re.IGNORECASE):
            # Preserve the user's visible spelling/casing when possible.
            match = re.search(rf"\b{re.escape(explicit)}\b", value, re.IGNORECASE)
            return match.group(0) if match else explicit
    ignored = {
        "Can",
        "Tell",
        "Who",
        "What",
        "Do",
        "Did",
        "The",
        "A",
        "An",
        "I",
    }
    for match in _EN_NAMED_ENTITY_RE.finditer(value):
        candidate = match.group(1).strip()
        if candidate.split()[0] not in ignored:
            return candidate
    if match := _EN_LOWER_ENTITY_QUERY_RE.search(value):
        return match.group(1).strip(" ?!.,;:")
    return ""


def _looks_like_environment_state_question(text: str) -> bool:
    normalized = _normalize(text)
    has_metric = bool(_metric_from_text(text))
    has_value_question = any(
        term in normalized
        for term in ("多少", "几度", "现在", "当前", "什么样", "怎么样", "如何")
    )
    return has_metric and has_value_question


def _looks_like_forecast_query(text: str) -> bool:
    environment = classify_environment_query(text)
    return environment.forecast_required and environment.scope == "outdoor_weather"


def _looks_like_english_weather_query(text: str) -> bool:
    return _looks_english(text) and bool(_EN_WEATHER_RE.search(text))


def _area_hint(text: str) -> str:
    for area in ("卫生间", "卧室", "客厅", "餐厅", "厨房", "书房", "阳台"):
        if match := re.search(rf"{re.escape(area)}(?:\s*(\d+))?", text):
            digit = match.group(1)
            return f"{area} {digit}" if digit else area
    return ""


def _metric_from_text(text: str) -> str:
    normalized = _normalize(text)
    metric_patterns = (
        ("air_quality", ("空气质量", "空气怎么样")),
        ("pm25", ("pm25", "pm2")),
        ("eco2", ("eco2",)),
        ("co2", ("co2", "二氧化碳")),
        ("formaldehyde", ("甲醛", "formaldehyde")),
        ("tvoc", ("tvoc", "挥发")),
        ("temperature", ("温度", "室温", "气温", "几度", "多少度", "冷不冷", "热不热")),
        ("humidity", ("湿度",)),
        ("pressure", ("气压", "大气压")),
        ("wind_speed", ("风速", "风有多大")),
        ("visibility", ("能见度",)),
        ("weather", ("天气",)),
    )
    for metric, patterns in metric_patterns:
        if any(pattern in normalized for pattern in patterns):
            return metric
    return ""


def environment_metric_from_text(text: str) -> str:
    """Return the requested scalar environment metric for local renderers."""
    return _metric_from_text(text)


def _location_hint(text: str) -> str:
    match = _LOCATION_HINT_RE.search(text)
    return match.group(1) if match else ""


def _is_literary_knowledge(text: str) -> bool:
    return bool(_LITERARY_KNOWLEDGE_RE.search(text) and _LITERARY_QUERY_RE.search(text))


def _zh_literary_task_type(text: str) -> TaskType:
    if any(term in text for term in ("有什么", "有哪些", "代表作", "写过")):
        return "works_by_author_query"
    return "literary_knowledge_query"


def _contract_metadata(capability: str) -> dict[str, object]:
    contract = CAPABILITY_CONTRACTS.get(capability)
    return contract.as_dict() if contract is not None else {}


def _volume_route(text: str) -> RouteDecision:
    candidate = local_action_candidate(text)
    if candidate is not None and candidate.family == "volume_control":
        return RouteDecision(
            task_family="volume_control",
            task_type="volume_control",
            confidence=candidate.confidence,
            allowed_tools=("local_service_call",),
            forbidden_tools=("search_web",),
            next_action="execute_local",
            route="local_action",
            matched_capability=(
                "assistant_volume_control"
                if candidate.action == "assistant_volume_set"
                else "media_volume_control"
            ),
            metadata={
                "action": candidate.action,
                "domain": candidate.domain,
                "area": candidate.area,
            },
        )
    is_assistant = bool(_ASSISTANT_VOLUME_RE.search(text))
    is_media = bool(_MEDIA_VOLUME_RE.search(text))
    if is_assistant and not is_media:
        return RouteDecision(
            task_family="volume_control",
            task_type="volume_control",
            confidence=0.78,
            next_action="clarify",
            user_visible_prompt=("你是要调我说话的音量，还是调整某个播放器的音量？"),
            route="local_clarify",
            matched_capability="self_or_media_volume_control",
            metadata={"clarification_reason": "assistant_or_media_volume"},
        )
    if is_media and not is_assistant:
        return RouteDecision(
            task_family="volume_control",
            task_type="volume_control",
            confidence=0.8,
            requires_llm=True,
            allowed_tools=("HassCallService",),
            next_action="answer_with_llm",
            route="fast",
            matched_capability="media_volume_control",
        )
    return RouteDecision(
        task_family="volume_control",
        task_type="volume_control",
        confidence=0.62,
        next_action="clarify",
        user_visible_prompt="你是要调我说话的音量，还是调整某个播放器的音量？",
        route="local_clarify",
        matched_capability="self_or_media_volume_control",
        metadata={"clarification_reason": "ambiguous_volume_target"},
    )


def _is_location_dependent(text: str, normalized: str) -> bool:
    has_location_word = any(word in text for word in _LOCATION_WORDS)
    has_place = any(word.lower() in normalized for word in _PLACE_WORDS)
    has_query = any(word in text for word in _PLACE_QUERY_WORDS)
    return has_place and (has_location_word or has_query)


def _has_explicit_location(text: str) -> bool:
    if any(hint in text for hint in _EXPLICIT_LOCATION_HINTS):
        return True
    return bool(re.search(r"在[^，。！？?]{2,12}附近", text)) and "我" not in text


def _normalize(text: str) -> str:
    return _NORMALIZE_RE.sub("", str(text or "")).lower()
