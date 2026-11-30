"""Deterministic inventory answers from Home Assistant static context."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.components import conversation

    from .capabilities import RouteDecision

STATIC_CONTEXT_MARKER = "Static Context:"
MAX_DEVICE_EXAMPLES = 8
INVENTORY_SCORE_THRESHOLD = 4

InventoryTaskType = Literal[
    "device_inventory_query",
    "area_inventory_query",
    "domain_inventory_query",
    "capability_query",
    "exposed_context_query",
]
EntitySource = Literal["static_context", "live_context", "ha_registry"]

_DEVICE_START_RE = re.compile(r"^\s*-\s*names:\s*(?P<names>.+?)\s*$")
_FIELD_RE = re.compile(r"^\s*(?P<key>[a-z_]+):\s*(?P<value>.*?)\s*$")
_TEXT_NORMALIZE_RE = re.compile(r"[\s《》「」『』“”\"'`·.。,:：，、_\-—!?！？]+")

CONTROLLABLE_DOMAINS = {
    "automation",
    "climate",
    "cover",
    "fan",
    "humidifier",
    "light",
    "lock",
    "media_player",
    "scene",
    "script",
    "switch",
    "timer",
    "todo",
    "vacuum",
    "water_heater",
}

DOMAIN_LABELS = {
    "alarm_control_panel": "安防报警",
    "assist_satellite": "语音助手终端",
    "automation": "自动化",
    "binary_sensor": "状态传感器",
    "button": "按钮",
    "camera": "摄像头",
    "climate": "空调/温控",
    "cover": "窗帘/门窗",
    "fan": "风扇",
    "humidifier": "加湿器",
    "input_boolean": "虚拟开关",
    "input_number": "数值设置",
    "input_select": "选项设置",
    "lawn_mower": "割草机",
    "light": "灯",
    "lock": "门锁",
    "media_player": "媒体播放器",
    "number": "数值调节",
    "remote": "遥控器",
    "scene": "场景",
    "script": "脚本",
    "select": "模式选项",
    "sensor": "传感器",
    "siren": "警报器",
    "switch": "开关",
    "timer": "计时器",
    "todo": "清单",
    "vacuum": "扫地机",
    "valve": "阀门",
    "water_heater": "热水器",
    "weather": "天气",
}

DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("light", ("灯", "灯光", "照明")),
    ("climate", ("空调", "温控", "暖气", "制冷", "制热")),
    ("fan", ("风扇", "循环扇")),
    ("sensor", ("传感器", "温度", "湿度", "温湿度", "空气质量", "pm25", "co2", "tvoc")),
    ("switch", ("开关", "模式", "童锁", "物理控制锁")),
    ("media_player", ("媒体", "播放器", "音箱", "homepod", "扬声器")),
    ("lock", ("门锁", "锁")),
    ("water_heater", ("热水器",)),
    ("weather", ("天气",)),
    ("todo", ("清单", "购物")),
)

_ROOM_LIST_ZH_TERMS = ("房间", "区域", "屋子")
_ROOM_LIST_EN_RE = re.compile(
    r"\b(?:how\s+many|what|which|list)\s+(?:all\s+|the\s+)?(?:rooms?|areas?)\b",
    re.IGNORECASE,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

QUERY_TERMS = ("哪些", "什么", "啥", "多少", "几个", "列表", "清单", "列一下", "列出来")
CAPABILITY_TERMS = (
    "看到",
    "看见",
    "查看",
    "接入",
    "暴露",
    "控制",
    "管理",
    "支持",
    "能用",
)
CONTROL_TERMS = ("控制", "操作", "开关", "打开", "关闭", "调节", "设置")
EXISTENCE_TERMS = ("有", "都有", "有啥", "有什么")
SUBJECT_TERMS = ("设备", "实体", "东西", "装置", "能力", "功能", "项目")
LOCATION_HINTS = ("家里", "全屋", "房间", "区域")
COMMON_AREAS = ("卧室", "客厅", "餐厅", "厨房", "书房", "卫生间", "阳台")
STATE_VALUE_PHRASES = (
    "是多少",
    "多少度",
    "几度",
    "当前",
    "现在",
    "怎么样",
    "如何",
    "冷不冷",
    "热不热",
)
SCALAR_STATE_TERMS = ("温度", "湿度", "pm25", "co2", "tvoc", "空气质量", "天气")
STATE_UNAVAILABLE_VALUES = {"", "unknown", "unavailable", "none", "null"}
STATE_METRIC_ORDER = (
    "pm25",
    "co2",
    "eco2",
    "tvoc",
    "formaldehyde",
    "temperature",
    "humidity",
    "weather",
)
STATE_METRIC_LABELS = {
    "pm25": "PM2.5",
    "co2": "CO2",
    "eco2": "eCO2",
    "tvoc": "TVOC",
    "formaldehyde": "甲醛",
    "temperature": "温度",
    "humidity": "湿度",
    "weather": "天气",
}
STATE_ENTITY_PATTERNS = (
    ("pm25", ("pm25", "pm2")),
    ("eco2", ("eco2",)),
    ("co2", ("co2", "二氧化碳")),
    ("tvoc", ("tvoc", "挥发")),
    ("formaldehyde", ("甲醛", "formaldehyde")),
    ("temperature", ("温度", "temperature")),
    ("humidity", ("湿度", "humidity")),
)
INVENTORY_ENUMERATION_TERMS = (
    "设备",
    "实体",
    "传感器",
    "列表",
    "清单",
    "哪些",
    "有什么",
    "有啥",
)


@dataclass(frozen=True, slots=True)
class ExposedEntity:
    """One entity exposed to the assistant."""

    name: str
    domain: str
    areas: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    state: str = ""
    unit_of_measurement: str = ""
    attributes: tuple[tuple[str, str], ...] = ()
    entity_id: str | None = None
    can_control: bool = False
    can_read_state: bool = True
    source: EntitySource = "static_context"


StaticDevice = ExposedEntity


@dataclass(frozen=True, slots=True)
class InventoryQuerySpec:
    """Structured inventory query derived from user text."""

    task_type: InventoryTaskType
    area: str = ""
    domain: str = ""
    capability: Literal["control", "read", "any"] = "any"
    rooms_only: bool = False


@dataclass(frozen=True, slots=True)
class _InventorySignals:
    """Semantic slots used to route static-context inventory questions."""

    area: str
    domain: str
    has_query: bool
    has_capability: bool
    has_control: bool
    has_existence: bool
    has_subject: bool
    has_location: bool
    has_state_value_query: bool
    mentions_assistant: bool
    is_room_list_query: bool = False


@dataclass(frozen=True, slots=True)
class InventoryRenderResult:
    """Rendered spoken summary plus debug metadata."""

    speech: str
    spec: InventoryQuerySpec
    entity_count: int
    areas: tuple[str, ...]
    domains: tuple[str, ...]
    entities: tuple[ExposedEntity, ...]

    def trace_attrs(self) -> dict[str, object]:
        """Return Voice Harness timeline attrs for the local renderer."""
        return {
            "task_type": self.spec.task_type,
            "source": "static_context_index",
            "area": self.spec.area,
            "domain": self.spec.domain,
            "capability": self.spec.capability,
            "entity_count": self.entity_count,
            "area_count": len(self.areas),
            "domain_count": len(self.domains),
            "areas": list(self.areas),
            "domains": list(self.domains),
            "entities": [
                {
                    "name": entity.name,
                    "domain": entity.domain,
                    "areas": list(entity.areas),
                    "can_control": entity.can_control,
                    "can_read_state": entity.can_read_state,
                    "source": entity.source,
                }
                for entity in self.entities
            ],
            "llm_used": False,
            "tools_used": [],
        }


@dataclass(frozen=True, slots=True)
class ScalarStateRenderResult:
    """Rendered spoken state summary plus debug metadata."""

    speech: str
    task_type: str
    source: str
    entity_count: int
    entities: tuple[ExposedEntity, ...]
    metrics: tuple[str, ...]
    answerable: bool = True
    missing_requirements: tuple[str, ...] = ()
    required_data: tuple[str, ...] = ()
    available_data: tuple[str, ...] = ()
    skipped_entities: tuple[str, ...] = ()
    target_covered: bool = True
    outcome_reason: str = ""

    def trace_attrs(self) -> dict[str, object]:
        """Return Voice Harness timeline attrs for the local state renderer."""
        return {
            "task_type": self.task_type,
            "source": self.source,
            "entity_count": self.entity_count,
            "metrics": list(self.metrics),
            "answerable": self.answerable,
            "missing_requirements": list(self.missing_requirements),
            "required_data": list(self.required_data),
            "available_data": list(self.available_data),
            "skipped_entities": list(self.skipped_entities),
            "target_covered": self.target_covered,
            "outcome_reason": self.outcome_reason,
            "entities": [
                {
                    "name": entity.name,
                    "domain": entity.domain,
                    "areas": list(entity.areas),
                    "state": entity.state,
                    "unit_of_measurement": entity.unit_of_measurement,
                    "attributes": dict(entity.attributes),
                    "entity_id": entity.entity_id,
                    "source": entity.source,
                }
                for entity in self.entities
            ],
            "llm_final_used": False,
        }


class ExposedEntityIndex:
    """Structured index over assistant-exposed static entities."""

    def __init__(
        self,
        entities: Iterable[ExposedEntity],
        *,
        known_areas: Iterable[str] | None = None,
    ) -> None:
        self.entities = tuple(_dedup_entities(list(entities)))
        self.by_area = _group_by_area(self.entities)
        self.by_domain = _group_by_domain(self.entities)
        self._known_areas = tuple(
            dict.fromkeys(
                stripped
                for area in (known_areas or ())
                if isinstance(area, str) and (stripped := area.strip())
            )
        )

    @property
    def entity_count(self) -> int:
        """Return exposed entity count."""
        return len(self.entities)

    @property
    def areas(self) -> tuple[str, ...]:
        """Return known areas."""
        return tuple(sorted(self.by_area))

    @property
    def all_areas(self) -> tuple[str, ...]:
        """Return all known HA rooms plus any additional exposed entity areas."""
        seen: dict[str, None] = dict.fromkeys(self._known_areas)
        for area in sorted(self.by_area):
            if area != "__none__":
                seen.setdefault(area, None)
        return tuple(seen)

    @property
    def domains(self) -> tuple[str, ...]:
        """Return known domains."""
        return tuple(sorted(self.by_domain))

    @classmethod
    def from_content(
        cls,
        content: list[conversation.Content],
        *,
        known_areas: Iterable[str] | None = None,
    ) -> ExposedEntityIndex:
        """Build an index from HA chat-log static context."""
        return cls(parse_static_devices_from_content(content), known_areas=known_areas)

    def area_from_text(self, text: str) -> str:
        """Resolve an area mention from indexed areas and common area words."""
        normalized = _normalize_query_text(text)
        for area in sorted((*self.all_areas, *COMMON_AREAS), key=len, reverse=True):
            if area and area in normalized:
                return area
        return ""

    def domain_from_text(self, text: str) -> str:
        """Resolve a domain mention from domain labels and keyword aliases."""
        normalized = _normalize_query_text(text)
        for domain in self.domains:
            label = DOMAIN_LABELS.get(domain, domain)
            if label and label in normalized:
                return domain
        return _domain_from_keywords(normalized)

    def query(self, spec: InventoryQuerySpec) -> tuple[ExposedEntity, ...]:
        """Return entities matching the query spec."""
        entities = self.entities
        if spec.area:
            entities = tuple(entity for entity in entities if spec.area in entity.areas)
        if spec.domain:
            entities = tuple(
                entity
                for entity in entities
                if _entity_matches_domain(entity, spec.domain)
            )
        if spec.capability == "control":
            entities = tuple(entity for entity in entities if entity.can_control)
        elif spec.capability == "read":
            entities = tuple(entity for entity in entities if entity.can_read_state)
        return entities

    def render(self, text: str) -> InventoryRenderResult | None:
        """Render a deterministic spoken inventory summary."""
        spec = classify_inventory_query(text, self)
        if spec is None:
            return None
        if spec.rooms_only:
            areas = self.all_areas
            return InventoryRenderResult(
                speech=_render_room_list_summary(text, areas),
                spec=spec,
                entity_count=len(self.entities),
                areas=areas,
                domains=(),
                entities=(),
            )
        if not self.entities:
            return InventoryRenderResult(
                speech="我暂时看不到设备列表。",
                spec=spec,
                entity_count=0,
                areas=(),
                domains=(),
                entities=(),
            )

        entities = self.query(spec)
        if not entities:
            speech = f"我能看到一些设备，但没有找到{_scope_label(spec)}。"
        elif spec.task_type == "capability_query":
            speech = _render_capability_summary(entities)
        elif spec.task_type == "domain_inventory_query":
            speech = _render_domain_summary(spec, entities)
        elif spec.task_type == "area_inventory_query":
            speech = _render_area_summary(spec, entities)
        elif spec.task_type == "exposed_context_query":
            speech = _render_exposed_context_summary(spec, entities)
        else:
            speech = _render_device_summary(entities)

        return InventoryRenderResult(
            speech=speech,
            spec=spec,
            entity_count=len(entities),
            areas=tuple(sorted({area for entity in entities for area in entity.areas})),
            domains=tuple(sorted({entity.domain for entity in entities})),
            entities=entities,
        )


def classify_inventory_query(
    text: str,
    index: ExposedEntityIndex | None = None,
) -> InventoryQuerySpec | None:
    """Classify inventory/static-context queries using semantic slots."""
    normalized = _normalize_query_text(text)
    if not normalized:
        return None

    signals = _inventory_signals(normalized, index, raw_text=text)
    if not _is_inventory_intent(signals):
        return None
    return _spec_from_inventory_signals(signals)


def _inventory_signals(
    normalized: str,
    index: ExposedEntityIndex | None,
    *,
    raw_text: str = "",
) -> _InventorySignals:
    """Extract route signals without deciding facts or permissions."""
    area = index.area_from_text(normalized) if index else _area_from_common(normalized)
    domain = (
        index.domain_from_text(normalized)
        if index
        else _domain_from_keywords(normalized)
    )
    has_query = _contains_any(normalized, QUERY_TERMS)
    has_capability = _contains_any(normalized, CAPABILITY_TERMS)
    has_control = _contains_any(normalized, CONTROL_TERMS)
    has_existence = _contains_any(normalized, EXISTENCE_TERMS)
    has_subject = bool(domain) or _contains_any(normalized, SUBJECT_TERMS)
    has_location = bool(area) or _contains_any(normalized, LOCATION_HINTS)
    has_state_value_query = _looks_like_scalar_state_query(normalized, domain)
    mentions_assistant = "你" in normalized or "助手" in normalized
    is_room_list_query = (
        not area
        and not domain
        and not has_subject
        and not has_control
        and not has_state_value_query
        and (
            (
                _contains_any(normalized, _ROOM_LIST_ZH_TERMS)
                and (has_query or has_existence)
            )
            or bool(_ROOM_LIST_EN_RE.search(raw_text))
        )
    )
    return _InventorySignals(
        area=area,
        domain=domain,
        has_query=has_query,
        has_capability=has_capability,
        has_control=has_control,
        has_existence=has_existence,
        has_subject=has_subject,
        has_location=has_location,
        has_state_value_query=has_state_value_query,
        mentions_assistant=mentions_assistant,
        is_room_list_query=is_room_list_query,
    )


def _spec_from_inventory_signals(signals: _InventorySignals) -> InventoryQuerySpec:
    """Convert inventory signals into the deterministic local route."""
    if signals.is_room_list_query:
        return InventoryQuerySpec("area_inventory_query", rooms_only=True)
    capability: Literal["control", "read", "any"] = "any"
    if signals.has_control:
        capability = "control"
    if signals.has_control and not signals.area and not signals.domain:
        return InventoryQuerySpec("capability_query", capability="control")
    if signals.domain:
        return InventoryQuerySpec(
            "domain_inventory_query",
            area=signals.area,
            domain=signals.domain,
            capability=capability,
        )
    if signals.area:
        return InventoryQuerySpec(
            "area_inventory_query",
            area=signals.area,
            capability=capability,
        )
    if (
        not (signals.has_subject and signals.has_query)
        and signals.has_capability
        and signals.mentions_assistant
    ):
        return InventoryQuerySpec("exposed_context_query", capability=capability)
    return InventoryQuerySpec("device_inventory_query", capability=capability)


def is_device_inventory_query(text: str) -> bool:
    """Return whether text asks about exposed inventory/capabilities."""
    return classify_inventory_query(text) is not None


def render_device_inventory_answer(
    text: str,
    content: list[conversation.Content],
    *,
    known_areas: Iterable[str] | None = None,
) -> str | None:
    """Render a short deterministic inventory answer from static context."""
    result = render_device_inventory(text, content, known_areas=known_areas)
    return result.speech if result else None


def render_device_inventory(
    text: str,
    content: list[conversation.Content],
    *,
    known_areas: Iterable[str] | None = None,
) -> InventoryRenderResult | None:
    """Render inventory answer and debug metadata."""
    return ExposedEntityIndex.from_content(content, known_areas=known_areas).render(
        text
    )


def render_scalar_state_answer(  # noqa: PLR0911
    text: str,
    tool_result: dict[str, object],
    *,
    task_type: str = "home_state",
    route_decision: RouteDecision | None = None,
) -> ScalarStateRenderResult | None:
    """Render deterministic scalar state answers from GetLiveContext output."""
    if tool_result.get("success") is False or tool_result.get("error"):
        return None
    raw_result = tool_result.get("result")
    if not isinstance(raw_result, str) or not raw_result.strip():
        return None

    entities = tuple(
        entity
        for entity in parse_static_devices(raw_result, source="live_context")
        if entity.domain
        in {
            "climate",
            "cover",
            "fan",
            "humidifier",
            "light",
            "lock",
            "media_player",
            "sensor",
            "switch",
            "vacuum",
            "weather",
        }
        and entity.state
    )
    if not entities:
        return None

    required_data = _required_data(route_decision)
    available_data = _available_data(entities)
    if getattr(route_decision, "task_type", "") == "device_state_query":
        return _render_device_state_query(
            entities,
            text=text,
            task_type=task_type,
            route_decision=route_decision,
            required_data=required_data,
            available_data=available_data,
        )
    if _forecast_required(route_decision):
        return ScalarStateRenderResult(
            speech=_forecast_missing_speech(route_decision),
            task_type=task_type,
            source="GetLiveContext",
            entity_count=len(entities),
            entities=entities,
            metrics=("weather",),
            answerable=False,
            missing_requirements=("forecast",),
            required_data=required_data,
            available_data=available_data,
        )

    metrics = state_metrics_from_text(text)
    if not metrics and getattr(route_decision, "scope", "") != "home_summary":
        return None
    if _is_home_temperature_summary(route_decision, metrics):
        return _render_home_temperature_summary(
            entities,
            task_type=task_type,
            required_data=required_data,
            available_data=available_data,
        )

    candidate_entities = entities
    if _requires_outdoor_weather(route_decision):
        location = _normalize_query_text(getattr(route_decision, "location_hint", ""))
        candidate_entities = tuple(
            entity
            for entity in entities
            if _is_outdoor_weather_entity(entity)
            and (
                not location
                or location
                in _normalize_query_text(f"{entity.name} {' '.join(entity.areas)}")
            )
        )
        if not candidate_entities:
            return ScalarStateRenderResult(
                speech="我现在只能看到当前室内读数，还没有室外天气数据。",
                task_type=task_type,
                source="GetLiveContext",
                entity_count=len(entities),
                entities=entities,
                metrics=metrics or ("weather",),
                answerable=False,
                missing_requirements=("outdoor_weather",),
                required_data=required_data,
                available_data=available_data,
            )

    area = str(
        (getattr(route_decision, "metadata", {}) or {}).get("area")
        or _area_from_common(text)
    )
    room_query = getattr(
        route_decision, "scope", ""
    ) == "indoor_environment" and not any(
        word in text for word in ("空调", "暖气", "温控")
    )
    candidate_entities = tuple(
        entity
        for entity in candidate_entities
        if (not area or area in entity.areas or area in entity.name)
        and (not room_query or entity.domain == "sensor")
    )
    selected = _select_state_entities(candidate_entities, metrics)
    if not selected:
        if _requires_outdoor_weather(route_decision):
            return ScalarStateRenderResult(
                speech="我现在只能看到当前室内读数，还没有室外天气数据。",
                task_type=task_type,
                source="GetLiveContext",
                entity_count=len(entities),
                entities=entities,
                metrics=metrics or ("weather",),
                answerable=False,
                missing_requirements=("outdoor_weather",),
                required_data=required_data,
                available_data=available_data,
            )
        return None

    speech = _render_scalar_state_summary(text, selected, metrics)
    supplied = {
        _metric_for_entity(entity)
        for entity in selected
        if _state_metric_is_available(entity, _metric_for_entity(entity))
    }
    # A general summary does not require sensors the home does not have.
    requested = state_metrics_from_text(text, include_air_quality=False)
    missing = tuple(metric for metric in requested if metric not in supplied)
    selected_metrics = {_metric_for_entity(entity) for entity in selected}
    speech += "".join(
        f"{STATE_METRIC_LABELS[metric]}当前不可用。"
        for metric in missing
        if metric not in selected_metrics
    )
    answerable = bool(supplied) and not missing
    return ScalarStateRenderResult(
        speech=speech,
        task_type=task_type,
        source="GetLiveContext",
        entity_count=len(selected),
        entities=selected,
        metrics=metrics,
        required_data=required_data,
        available_data=available_data,
        answerable=answerable,
        missing_requirements=missing,
        outcome_reason="answered" if answerable else "requested_metric_missing",
    )


def _forecast_required(route_decision: RouteDecision | None) -> bool:
    return bool(getattr(route_decision, "forecast_required", False))


def _requires_outdoor_weather(route_decision: RouteDecision | None) -> bool:
    return getattr(route_decision, "scope", "") == "outdoor_weather"


def _is_home_temperature_summary(
    route_decision: RouteDecision | None,
    metrics: tuple[str, ...],
) -> bool:
    return getattr(route_decision, "task_type", "") == "home_temperature_summary" or (
        getattr(route_decision, "scope", "") == "home_summary"
        and "temperature" in metrics
    )


def _forecast_missing_speech(route_decision: RouteDecision | None) -> str:
    horizon = str(getattr(route_decision, "time_horizon", "") or "")
    label = "明天" if horizon == "tomorrow" else "未来"
    return f"我现在只能看到当前读数，还没有{label}的预报数据。"


def _required_data(route_decision: RouteDecision | None) -> tuple[str, ...]:
    if _forecast_required(route_decision):
        return ("weather_forecast",)
    if _requires_outdoor_weather(route_decision):
        return ("outdoor_weather",)
    if getattr(route_decision, "task_type", "") == "home_temperature_summary":
        return ("temperature_by_area",)
    if getattr(route_decision, "task_type", "") == "device_state_query":
        attribute = str(
            (route_decision.metadata or {}).get("requested_attribute") or "state"
        )
        return ("entity_state" if attribute == "state" else attribute,)
    return ("current_sensor_snapshot",)


def _available_data(entities: tuple[ExposedEntity, ...]) -> tuple[str, ...]:
    available: list[str] = []
    if any(entity.domain == "sensor" for entity in entities):
        available.append("current_sensor_snapshot")
    if any(_is_outdoor_weather_entity(entity) for entity in entities):
        available.append("outdoor_weather")
    if any(_metric_for_entity(entity) == "temperature" for entity in entities):
        available.append("temperature_by_area")
    if any(entity.domain == "weather" for entity in entities):
        available.append("weather_entity")
    if any(
        entity.domain
        in {
            "climate",
            "cover",
            "fan",
            "humidifier",
            "light",
            "lock",
            "media_player",
            "switch",
            "vacuum",
        }
        and entity.state not in {"unknown", "unavailable"}
        for entity in entities
    ):
        available.append("entity_state")
    available.extend(
        attribute
        for attribute in ("percentage", "preset_mode", "brightness", "volume_level")
        if any(
            _state_is_available(_entity_attribute(entity, attribute))
            for entity in entities
        )
    )
    return tuple(_dedup_names(available))


def _entity_matches_area(entity: ExposedEntity, area: str) -> bool:
    """Match *area* strictly so '卧室' never folds into '卧室 2'."""
    compact_area = re.sub(r"\s+", "", area).casefold()
    pattern = re.compile(rf"{re.escape(compact_area)}(?!\d)")
    labels = entity.areas or (entity.name,)
    return any(
        bool(pattern.search(re.sub(r"\s+", "", label).casefold())) for label in labels
    )


def _device_state_hints(target_hint: str) -> set[str]:
    """Expand canonical RoomMind / silent-HVAC hints across name + aliases."""
    silent_keys = {
        _normalize_query_text("空调静音"),
        _normalize_query_text("静音暖通控制"),
    }
    global_rm_keys = {
        _normalize_query_text("全屋自动温控"),
        _normalize_query_text("全局温控开关"),
    }
    room_rm_keys = {_normalize_query_text("自动温控")}
    vacation_keys = {_normalize_query_text("度假模式")}
    hints = {target_hint}
    if target_hint in silent_keys:
        hints.update(
            {
                *silent_keys,
                _normalize_query_text("全屋空调静音"),
                _normalize_query_text("空调静音模式"),
                _normalize_query_text("空调提示音静音"),
                _normalize_query_text("静音空调"),
            }
        )
    elif target_hint in global_rm_keys:
        hints.update(
            {
                *global_rm_keys,
                _normalize_query_text("全局温控"),
                _normalize_query_text("RoomMind主开关"),
                _normalize_query_text("RoomMind温控"),
            }
        )
    elif target_hint in room_rm_keys:
        hints.update(
            {
                *room_rm_keys,
                _normalize_query_text("智能温控"),
                _normalize_query_text("温控"),
            }
        )
    elif target_hint in vacation_keys:
        hints.update(
            {
                *vacation_keys,
                _normalize_query_text("离家度假模式"),
                _normalize_query_text("全屋度假模式"),
            }
        )
    return hints


_PLURAL_STATE_QUERY_RE = re.compile(
    r"(?:哪些|哪几个|哪几盏|哪几台|有没有|所有|全部|几个|多少个)"
    r"|\b(?:which|what|any|all)\b.*\b(?:lights?|lamps?|devices?|fans?|switches?|are\s+on|are\s+off)\b",
    re.IGNORECASE,
)
_STATE_FILTER_ON_RE = re.compile(r"(开着|打开着|开启|亮着|运行中|\bon\b|\bopen\b)", re.IGNORECASE)
_STATE_FILTER_OFF_RE = re.compile(r"(关着|关闭|熄灭|\boff\b|\bclosed\b)", re.IGNORECASE)


def _clean_spoken_entity_name(
    name: str,
    *,
    domain: str = "",
    aliases: tuple[str, ...] = (),
) -> str:
    """Return a concise human-friendly device name without redundant suffixes or SKU noise."""
    del aliases
    base = str(name or "").split(",", 1)[0].strip() or str(name or "")
    if domain == "light":
        base = re.sub(r"E27\s*\d+lm智能", "", base, flags=re.IGNORECASE)
        base = re.sub(r"LED光感", "", base, flags=re.IGNORECASE)
        base = re.sub(r"\bV\d+\b", "", base, flags=re.IGNORECASE)
        base = re.sub(r"^(?:Yeelight\s+|宜家)\s*", "", base, flags=re.IGNORECASE)
        base = re.sub(r"\s+", " ", base).strip()
        if re.search(
            r"(?:灯|灯泡|挂灯|台灯|吸顶灯|lamp|light|bulb)\s+(?:灯|light)$",
            base,
            re.IGNORECASE,
        ):
            base = re.sub(r"\s+(?:灯|light)$", "", base, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", base).strip() or str(name or "")


def _is_plural_state_query(text: str) -> bool:
    return bool(_PLURAL_STATE_QUERY_RE.search(str(text or "")))


def _requested_state_filter(text: str) -> str:
    s = str(text or "")
    if _STATE_FILTER_ON_RE.search(s) and not _STATE_FILTER_OFF_RE.search(s):
        return "on"
    if _STATE_FILTER_OFF_RE.search(s) and not _STATE_FILTER_ON_RE.search(s):
        return "off"
    return ""


def _render_device_state_query(
    entities: tuple[ExposedEntity, ...],
    *,
    text: str = "",
    task_type: str,
    route_decision: RouteDecision | None,
    required_data: tuple[str, ...],
    available_data: tuple[str, ...],
) -> ScalarStateRenderResult:
    metadata = getattr(route_decision, "metadata", {}) or {}
    attribute = str(metadata.get("requested_attribute") or "state")
    domain = str(metadata.get("domain") or "")
    area = str(metadata.get("area") or "")
    target_hint = _normalize_query_text(str(metadata.get("device_hint") or ""))
    latin = sum(1 for ch in text if ("a" <= ch <= "z") or ("A" <= ch <= "Z"))
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    is_en = latin >= 2 and (cjk == 0 or latin >= cjk * 4)
    candidates = tuple(entity for entity in entities if entity.domain == domain)
    if area:
        candidates = tuple(
            entity for entity in candidates if _entity_matches_area(entity, area)
        )
    if target_hint:
        hints = _device_state_hints(target_hint)
        candidates = tuple(
            entity
            for entity in candidates
            if any(
                hint in _normalize_query_text(label)
                for hint in hints
                for label in (entity.name, *entity.aliases)
            )
        )
        if not area and len(candidates) > 1:
            global_only = tuple(entity for entity in candidates if not entity.areas)
            if global_only:
                candidates = global_only

    label = DOMAIN_LABELS.get(domain, target_hint or "设备")
    if not candidates:
        area_label = f"{area}的" if area else ""
        return ScalarStateRenderResult(
            speech=(
                f"I couldn't find any matching {domain or 'device'} state."
                if is_en
                else f"我没有找到{area_label}{label}的当前状态。"
            ),
            task_type=task_type,
            source="GetLiveContext",
            entity_count=0,
            entities=(),
            metrics=("state",),
            answerable=False,
            missing_requirements=("target_device",),
            required_data=required_data,
            available_data=available_data,
            target_covered=False,
            outcome_reason="requested_target_missing",
        )
    if len(candidates) > 1:
        if _is_plural_state_query(text):
            state_filter = _requested_state_filter(text)
            valid = tuple(
                e for e in candidates if e.state not in {"unknown", "unavailable"}
            )
            if state_filter in {"on", "off"}:
                want_on = state_filter == "on"
                matched = tuple(
                    e
                    for e in valid
                    if (e.state in {"on", "open", "unlocked", "playing", "cleaning"})
                    == want_on
                )
                clean_names = [
                    _clean_spoken_entity_name(e.name, domain=domain, aliases=e.aliases)
                    for e in matched
                ]
                if matched:
                    if is_en:
                        names = ", ".join(clean_names)
                        verb = "on" if want_on else "off"
                        speech = f"{area + ' ' if area else ''}currently {verb}: {names}."
                    else:
                        names = "、".join(clean_names)
                        verb = "开着" if want_on else "关着"
                        prefix = f"{area}现在{verb}的有：" if area else f"现在{verb}的有："
                        speech = f"{prefix}{names}。"
                else:
                    if is_en:
                        verb = "on" if want_on else "off"
                        speech = f"No {domain or 'devices'} are currently {verb}{(' in ' + area) if area else ''}."
                    else:
                        verb = "开着" if want_on else "关着"
                        prefix = f"{area}目前没有" if area else "目前没有"
                        speech = f"{prefix}{label}{verb}。"
                return ScalarStateRenderResult(
                    speech=speech,
                    task_type=task_type,
                    source="GetLiveContext",
                    entity_count=len(matched),
                    entities=matched,
                    metrics=("state",),
                    answerable=True,
                    required_data=required_data,
                    available_data=available_data,
                    target_covered=True,
                    outcome_reason="answered",
                )
            on_names = [
                _clean_spoken_entity_name(e.name, domain=domain, aliases=e.aliases)
                for e in valid
                if e.state in {"on", "open", "unlocked", "playing", "cleaning"}
            ]
            if on_names:
                speech = (
                    f"{len(on_names)} of {len(valid)} are on: {', '.join(on_names)}."
                    if is_en
                    else f"{area or ''}共有{len(valid)}个{label}，其中开着的有：{'、'.join(on_names)}。"
                )
            else:
                speech = (
                    f"All {len(valid)} are currently off."
                    if is_en
                    else f"{area or ''}共有{len(valid)}个{label}，目前都关着。"
                )
            return ScalarStateRenderResult(
                speech=speech,
                task_type=task_type,
                source="GetLiveContext",
                entity_count=len(valid),
                entities=valid,
                metrics=("state",),
                answerable=True,
                required_data=required_data,
                available_data=available_data,
                target_covered=True,
                outcome_reason="answered",
            )
        clean_list = [
            _clean_spoken_entity_name(entity.name, domain=domain, aliases=entity.aliases)
            for entity in candidates[:3]
        ]
        names = (", " if is_en else "、").join(clean_list)
        return ScalarStateRenderResult(
            speech=(
                f"Found multiple {domain or 'devices'}: {names}. Which one did you mean?"
                if is_en
                else f"找到多个{label}：{names}。你想问哪一个？"
            ),
            task_type=task_type,
            source="GetLiveContext",
            entity_count=len(candidates),
            entities=candidates[:3],
            metrics=("state",),
            answerable=False,
            missing_requirements=("target_device",),
            required_data=required_data,
            available_data=available_data,
            target_covered=True,
            outcome_reason="ambiguous_target",
        )
    selected = candidates[0]
    spoken_name = _clean_spoken_entity_name(
        selected.name, domain=domain, aliases=selected.aliases
    )
    available_data = _available_data((selected,))
    if selected.state in {"unknown", "unavailable"}:
        return ScalarStateRenderResult(
            speech=f"{spoken_name}当前状态不可用。",
            task_type=task_type,
            source="GetLiveContext",
            entity_count=1,
            entities=(selected,),
            metrics=("state",),
            answerable=False,
            missing_requirements=("entity_state",),
            required_data=required_data,
            available_data=available_data,
            target_covered=True,
            outcome_reason="state_unavailable",
        )
    value = (
        _entity_attribute(selected, attribute)
        if attribute != "state"
        else selected.state
    )
    if not _state_is_available(value):
        return ScalarStateRenderResult(
            speech=f"我能看到{spoken_name}的开关状态，但还没有它的{_device_attribute_label(attribute)}数据。",
            task_type=task_type,
            source="GetLiveContext",
            entity_count=1,
            entities=(selected,),
            metrics=(attribute,),
            answerable=False,
            missing_requirements=(attribute,),
            required_data=(attribute,),
            available_data=available_data,
            target_covered=True,
            outcome_reason="requested_attribute_missing",
        )
    speech = (
        f"{spoken_name}现在{_spoken_device_state(selected)}。"
        if attribute == "state"
        else _render_device_attribute(selected, attribute, value)
    )
    return ScalarStateRenderResult(
        speech=speech,
        task_type=task_type,
        source="GetLiveContext",
        entity_count=1,
        entities=(selected,),
        metrics=(attribute,),
        required_data=required_data,
        available_data=available_data,
        target_covered=True,
        outcome_reason="answered",
    )


def _device_attribute_label(attribute: str) -> str:
    return {
        "percentage": "速度百分比",
        "preset_mode": "预设模式",
        "brightness": "亮度",
        "volume_level": "音量",
    }.get(attribute, attribute)


def _render_device_attribute(entity: ExposedEntity, attribute: str, value: str) -> str:
    label = _device_attribute_label(attribute)
    if attribute in {"percentage", "brightness", "volume_level"}:
        try:
            number = float(value)
            scale = {"percentage": 1, "brightness": 100 / 255, "volume_level": 100}[
                attribute
            ]
            value = f"{number * scale:g}%"
        except ValueError:
            pass
    return f"{entity.name}当前{label}是 {value}。"


def _spoken_device_state(entity: ExposedEntity) -> str:
    state = entity.state.lower()
    if entity.domain == "lock":
        return {"locked": "锁着", "unlocked": "没锁"}.get(state, entity.state)
    if entity.domain == "cover":
        return {"open": "开着", "closed": "关着"}.get(state, entity.state)
    if state == "on":
        return "开着"
    if state == "off":
        return "关着"
    return entity.state


def _is_outdoor_weather_entity(entity: ExposedEntity) -> bool:
    normalized_name = _normalize_query_text(entity.name)
    normalized_areas = tuple(_normalize_query_text(area) for area in entity.areas)
    if entity.domain == "weather":
        return True
    if any(term in normalized_name for term in ("天气", "室外", "外面", "静安")):
        return True
    return any(area in {"室外", "户外", "阳台"} for area in normalized_areas)


def _render_home_temperature_summary(
    entities: tuple[ExposedEntity, ...],
    *,
    task_type: str,
    required_data: tuple[str, ...],
    available_data: tuple[str, ...],
) -> ScalarStateRenderResult:
    readings: list[tuple[str, ExposedEntity]] = []
    skipped: list[str] = []
    seen_labels: set[str] = set()
    for entity in entities:
        if entity.domain == "climate" or _metric_for_entity(entity) != "temperature":
            continue
        label = _summary_area_label(entity)
        if not _state_metric_is_available(entity, "temperature"):
            skipped.append(entity.name)
            continue
        if label in seen_labels:
            skipped.append(entity.name)
            continue
        seen_labels.add(label)
        readings.append((label, entity))

    if not readings:
        return ScalarStateRenderResult(
            speech="我现在没有看到可用的家里温度读数。",
            task_type=task_type,
            source="GetLiveContext",
            entity_count=0,
            entities=(),
            metrics=("temperature",),
            answerable=False,
            missing_requirements=("temperature_by_area",),
            required_data=required_data,
            available_data=available_data,
            skipped_entities=tuple(skipped),
        )

    parts = [
        f"{label} {_state_with_spoken_unit(entity)}" for label, entity in readings[:5]
    ]
    return ScalarStateRenderResult(
        speech=f"家里温度：{'，'.join(parts)}。",
        task_type=task_type,
        source="GetLiveContext",
        entity_count=len(readings),
        entities=tuple(entity for _, entity in readings),
        metrics=("temperature",),
        required_data=required_data,
        available_data=available_data,
        skipped_entities=tuple(skipped),
    )


def _summary_area_label(entity: ExposedEntity) -> str:
    normalized_name = _normalize_query_text(entity.name)
    if _is_outdoor_weather_entity(entity):
        if "静安" in normalized_name:
            return "室外/静安"
        return "室外"
    for area in entity.areas:
        if area:
            return area
    for area in COMMON_AREAS:
        if area in entity.name:
            return area
    return entity.name


def parse_static_devices_from_content(
    content: list[conversation.Content],
) -> list[ExposedEntity]:
    """Parse HA's plain-text static context from chat-log content."""
    entities: list[ExposedEntity] = []
    for item in content:
        if item.role != "system" or STATIC_CONTEXT_MARKER not in item.content:
            continue
        entities.extend(parse_static_devices(item.content))
    return _dedup_entities(entities)


def parse_static_devices(
    text: str,
    *,
    source: EntitySource = "static_context",
) -> list[ExposedEntity]:
    """Parse entity entries from a Home Assistant static context block."""
    entities: list[ExposedEntity] = []
    current_name = ""
    current_domain = ""
    current_areas: tuple[str, ...] = ()
    current_state = ""
    current_unit = ""
    current_attributes: dict[str, str] = {}

    def flush() -> None:
        if current_name and current_domain:
            entities.append(
                ExposedEntity(
                    name=_compact_spaces(current_name),
                    domain=current_domain.strip(),
                    areas=current_areas,
                    aliases=_aliases_for_name(current_name),
                    state=_clean_state_value(current_state),
                    unit_of_measurement=_clean_state_value(current_unit),
                    attributes=tuple(sorted(current_attributes.items())),
                    can_control=current_domain.strip() in CONTROLLABLE_DOMAINS,
                    can_read_state=True,
                    source=source,
                )
            )

    for line in str(text or "").splitlines():
        if match := _DEVICE_START_RE.match(line):
            flush()
            current_name = match.group("names")
            current_domain = ""
            current_areas = ()
            current_state = ""
            current_unit = ""
            current_attributes = {}
            continue
        if not current_name:
            continue
        if match := _FIELD_RE.match(line):
            key = match.group("key")
            value = _compact_spaces(match.group("value"))
            if key == "domain":
                current_domain = value
            elif key == "areas":
                current_areas = tuple(_split_areas(value))
            elif key == "state":
                current_state = value
            elif key == "unit_of_measurement":
                current_unit = value
            elif key in {
                "current_temperature",
                "temperature",
                "percentage",
                "preset_mode",
                "brightness",
                "volume_level",
            }:
                current_attributes[key] = _clean_state_value(value)
    flush()
    return entities


def _inventory_score(signals: _InventorySignals) -> int:
    score = 0
    score += 2 if signals.has_query else 0
    score += 2 if signals.has_capability else 0
    score += 2 if signals.has_subject else 0
    score += 1 if signals.has_location else 0
    score += 1 if signals.has_existence else 0
    score += 1 if signals.mentions_assistant else 0
    return score


def _is_inventory_intent(signals: _InventorySignals) -> bool:
    score = _inventory_score(signals)
    if signals.has_state_value_query and not (
        signals.has_capability and signals.mentions_assistant
    ):
        return False
    if signals.is_room_list_query:
        return True
    if signals.has_capability and (
        signals.has_query or signals.has_subject or signals.mentions_assistant
    ):
        return True
    if (
        signals.has_subject
        and signals.has_query
        and (
            signals.has_existence or signals.has_location or signals.mentions_assistant
        )
    ):
        return True
    return (
        signals.has_location
        and signals.has_query
        and signals.has_existence
        and (score >= INVENTORY_SCORE_THRESHOLD)
    )


def _looks_like_scalar_state_query(normalized: str, domain: str) -> bool:
    """Return true for value questions like temperature, humidity, AQI, weather."""
    if _contains_any(normalized, STATE_VALUE_PHRASES):
        return True
    if domain not in {"sensor", "weather", "climate"}:
        return False
    if "多少" not in normalized or _contains_any(
        normalized, INVENTORY_ENUMERATION_TERMS
    ):
        return False
    return _contains_any(normalized, SCALAR_STATE_TERMS)


def _render_room_list_summary(text: str, areas: tuple[str, ...]) -> str:
    if not _CJK_RE.search(text):
        if not areas:
            return "No rooms are configured yet."
        noun = "room" if len(areas) == 1 else "rooms"
        verb = "is" if len(areas) == 1 else "are"
        return f"There {verb} {len(areas)} {noun}: {', '.join(areas)}."
    if not areas:
        return "目前还没有配置房间。"
    return f"家里共有{len(areas)}个房间：{'、'.join(areas)}。"


def _render_device_summary(entities: tuple[ExposedEntity, ...]) -> str:
    area_parts = _area_domain_parts(entities)
    examples = _entity_names(entities)[:5]
    body = "，".join(area_parts)
    if examples:
        body += "，例如" + "、".join(examples)
    return f"我能看到这些设备：{body}。完整列表可以在面板里展开。"


def _render_area_summary(
    spec: InventoryQuerySpec,
    entities: tuple[ExposedEntity, ...],
) -> str:
    groups = "、".join(_domain_groups(entities))
    examples = "、".join(_entity_names(entities)[:MAX_DEVICE_EXAMPLES])
    return f"{spec.area}里我能看到{groups}，包括{examples}。"


def _render_domain_summary(
    spec: InventoryQuerySpec,
    entities: tuple[ExposedEntity, ...],
) -> str:
    label = DOMAIN_LABELS.get(spec.domain, spec.domain)
    examples = "、".join(_entity_names(entities)[:MAX_DEVICE_EXAMPLES])
    return f"我能看到的{label}包括{examples}。"


def _render_capability_summary(entities: tuple[ExposedEntity, ...]) -> str:
    controllable = tuple(entity for entity in entities if entity.can_control)
    groups = "、".join(_domain_groups(controllable or entities))
    examples = "、".join(_entity_names(controllable or entities)[:5])
    return f"我能控制{groups}，例如{examples}。高风险设备仍需要先确认。"


def _render_exposed_context_summary(
    spec: InventoryQuerySpec,
    entities: tuple[ExposedEntity, ...],
) -> str:
    if spec.domain == "weather":
        examples = "、".join(_entity_names(entities)[:MAX_DEVICE_EXAMPLES])
        return f"可以。我能看到天气或环境相关实体，包括{examples}。"
    return _render_device_summary(entities)


def _area_domain_parts(entities: tuple[ExposedEntity, ...]) -> list[str]:
    by_area = _group_by_area(entities)
    parts: list[str] = []
    for area, area_entities in sorted(by_area.items()):
        label = area if area != "__none__" else "未分区"
        parts.append(f"{label}的{'、'.join(_domain_groups(tuple(area_entities)))}")
    return parts[:4]


def _domain_groups(entities: tuple[ExposedEntity, ...]) -> list[str]:
    counts: dict[str, int] = {}
    for entity in entities:
        counts[entity.domain] = counts.get(entity.domain, 0) + 1
    return [
        f"{DOMAIN_LABELS.get(domain, domain)}{count}个"
        for domain, count in sorted(
            counts.items(),
            key=lambda item: (-item[1], item[0]),
        )
    ][:5]


def _entity_names(entities: tuple[ExposedEntity, ...]) -> list[str]:
    return _dedup_names(entity.name for entity in entities)


def _scope_label(spec: InventoryQuerySpec) -> str:
    label = ""
    if spec.area:
        label += f"{spec.area}的"
    if spec.domain:
        label += DOMAIN_LABELS.get(spec.domain, spec.domain)
    if spec.capability == "control" and not label:
        label = "可控制设备"
    return label or "匹配设备"


def _entity_matches_domain(entity: ExposedEntity, domain: str) -> bool:
    if entity.domain == domain:
        return True
    normalized_name = _normalize_query_text(entity.name)
    if domain == "weather":
        return "天气" in normalized_name or entity.domain == "weather"
    if domain == "sensor":
        return entity.domain == "sensor"
    return False


def state_metrics_from_text(
    text: str, *, include_air_quality: bool = True
) -> tuple[str, ...]:
    """Return requested measurements, optionally expanding a general air summary."""
    normalized = _normalize_query_text(text)
    metrics: list[str] = []
    if include_air_quality and ("空气质量" in normalized or "空气怎么样" in normalized):
        metrics.extend(("pm25", "co2", "eco2", "tvoc", "formaldehyde"))
    if "pm25" in normalized or "pm2" in normalized or "雾霾" in normalized:
        metrics.append("pm25")
    if re.search(r"(?<!e)co2", normalized) or "二氧化碳" in normalized:
        metrics.append("co2")
    if "eco2" in normalized:
        metrics.append("eco2")
    if "tvoc" in normalized or "挥发" in normalized:
        metrics.append("tvoc")
    if "甲醛" in normalized or "formaldehyde" in normalized:
        metrics.append("formaldehyde")
    if (
        "温度" in normalized
        or "温湿度" in normalized
        or "室温" in normalized
        or "多少度" in normalized
        or "几度" in normalized
        or "气温" in normalized
        or "冷不冷" in normalized
        or "热不热" in normalized
    ):
        metrics.append("temperature")
    if "湿度" in normalized:
        metrics.append("humidity")
    if "天气" in normalized:
        metrics.append("weather")
    return _ordered_metrics(metrics)


def _select_state_entities(
    entities: tuple[ExposedEntity, ...],
    metrics: tuple[str, ...],
) -> tuple[ExposedEntity, ...]:
    wanted = metrics or STATE_METRIC_ORDER
    selected_by_metric: dict[str, ExposedEntity] = {}
    for entity in entities:
        metric = _metric_for_entity(entity)
        if not metric or metric not in wanted:
            continue
        current = selected_by_metric.get(metric)
        if current is None or (
            not _state_metric_is_available(current, metric)
            and _state_metric_is_available(entity, metric)
        ):
            selected_by_metric[metric] = entity
    return tuple(
        selected_by_metric[metric]
        for metric in STATE_METRIC_ORDER
        if metric in selected_by_metric
    )


def _render_scalar_state_summary(
    text: str,
    entities: tuple[ExposedEntity, ...],
    metrics: tuple[str, ...],
) -> str:
    normalized = _normalize_query_text(text)
    if "空气质量" in normalized or {
        "pm25",
        "co2",
        "eco2",
        "tvoc",
        "formaldehyde",
    } & set(metrics):
        subject = "空气质量"
    elif "天气" in normalized or "weather" in metrics:
        subject = "天气相关"
    elif metrics == ("temperature",):
        subject = "温度"
    elif metrics == ("humidity",):
        subject = "湿度"
    else:
        subject = "状态"

    single_entity = entities[0] if len(entities) == 1 else None
    single_metric = _metric_for_entity(single_entity) if single_entity else ""
    if single_entity and single_metric in {"temperature", "humidity"}:
        return _render_single_scalar_state(text, single_entity, single_metric)

    available: list[str] = []
    unavailable: list[str] = []
    for entity in entities:
        metric = _metric_for_entity(entity)
        label = STATE_METRIC_LABELS.get(metric, entity.name)
        if _state_metric_is_available(entity, metric):
            available.append(f"{label} {_state_with_spoken_unit(entity)}")
        else:
            unavailable.append(label)

    if available:
        speech = f"{subject}：{'，'.join(available)}。"
        if unavailable:
            speech += f"{'、'.join(_dedup_names(unavailable))} 当前不可用。"
        return speech
    if unavailable:
        return f"{subject}传感器当前不可用：{'、'.join(_dedup_names(unavailable))}。"
    return f"我暂时没有看到{subject}读数。"


def _render_single_scalar_state(
    text: str,
    entity: ExposedEntity,
    metric: str,
) -> str:
    if entity.domain == "climate" and metric == "temperature":
        return _render_single_climate_temperature(entity)
    area = _state_area_label(text, entity)
    value = _clean_state_value(entity.state)
    label = STATE_METRIC_LABELS.get(metric, entity.name)
    if not _state_is_available(value):
        prefix = f"{area}{label}" if area else label
        return f"{prefix}当前不可用。"
    if metric == "temperature":
        prefix = f"{area}现在" if area else "现在"
        return f"{prefix} {value} 度。"
    if metric == "humidity":
        prefix = f"{area}湿度现在" if area else "湿度现在"
        return f"{prefix} {value}%。"
    return f"{label} {_state_with_spoken_unit(entity)}。"


def _render_single_climate_temperature(entity: ExposedEntity) -> str:
    label = entity.name or next(iter(entity.areas), "空调")
    current = _climate_current_temperature(entity)
    target = _climate_target_temperature(entity)
    if not _state_is_available(current) and not _state_is_available(target):
        return f"{label}当前温度不可用。"
    if _state_is_available(current) and _state_is_available(target):
        return (
            f"{label}当前 {_format_spoken_number(current)} 度，"
            f"设定 {_format_spoken_number(target)} 度。"
        )
    if _state_is_available(current):
        return f"{label}当前 {_format_spoken_number(current)} 度。"
    return f"{label}当前温度不可用，设定 {_format_spoken_number(target)} 度。"


def _metric_for_entity(entity: ExposedEntity) -> str:
    name = _normalize_query_text(entity.name)
    for metric, patterns in STATE_ENTITY_PATTERNS:
        if any(pattern in name for pattern in patterns):
            return metric
    if entity.domain == "climate":
        return "temperature"
    if entity.domain == "weather" or "天气" in name:
        return "weather"
    return ""


def _ordered_metrics(metrics: list[str]) -> tuple[str, ...]:
    seen = set(metrics)
    return tuple(metric for metric in STATE_METRIC_ORDER if metric in seen)


def _metric_sort_key(metric: str) -> int:
    try:
        return STATE_METRIC_ORDER.index(metric)
    except ValueError:
        return len(STATE_METRIC_ORDER)


def _state_is_available(value: str) -> bool:
    return _clean_state_value(value).lower() not in STATE_UNAVAILABLE_VALUES


def _state_metric_is_available(entity: ExposedEntity, metric: str) -> bool:
    if entity.domain == "climate" and metric == "temperature":
        value = _climate_current_temperature(entity)
        return _state_is_available(entity.state) and _state_is_available(value)
    if not _state_is_available(entity.state):
        return False
    if metric in STATE_METRIC_LABELS and metric != "weather":
        try:
            return math.isfinite(float(_clean_state_value(entity.state)))
        except ValueError:
            return False
    return True


def _unit_suffix(entity: ExposedEntity) -> str:
    unit = _clean_state_value(entity.unit_of_measurement)
    return f" {unit}" if unit else ""


def _state_with_spoken_unit(entity: ExposedEntity) -> str:
    if entity.domain == "climate":
        value = _climate_current_temperature(entity)
        if _state_is_available(value):
            return f"{_format_spoken_number(value)} 度"
    state = _clean_state_value(entity.state)
    unit = _clean_state_value(entity.unit_of_measurement)
    if unit in {"°C", "℃"}:
        return f"{state} 度"
    if unit == "%":
        return f"{state}%"
    return f"{state}{_unit_suffix(entity)}"


def _entity_attribute(entity: ExposedEntity, key: str) -> str:
    for attr_key, value in entity.attributes:
        if attr_key == key:
            return _clean_state_value(value)
    return ""


def _climate_current_temperature(entity: ExposedEntity) -> str:
    if entity.domain != "climate":
        return ""
    return _entity_attribute(entity, "current_temperature")


def _climate_target_temperature(entity: ExposedEntity) -> str:
    if entity.domain != "climate":
        return ""
    return _entity_attribute(entity, "temperature")


def _format_spoken_number(value: str) -> str:
    cleaned = _clean_state_value(value)
    try:
        number = float(cleaned)
    except ValueError:
        return cleaned
    if number.is_integer():
        return str(int(number))
    return f"{number:g}"


def _state_area_label(text: str, entity: ExposedEntity) -> str:
    return _area_from_common(text) or next(iter(entity.areas), "")


def _area_from_common(text: str) -> str:
    for area in sorted(COMMON_AREAS, key=len, reverse=True):
        if area in text:
            return area
    return ""


def _domain_from_keywords(text: str) -> str:
    for domain, keywords in DOMAIN_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return domain
    return ""


def _group_by_area(
    entities: tuple[ExposedEntity, ...],
) -> dict[str, list[ExposedEntity]]:
    grouped: dict[str, list[ExposedEntity]] = {}
    for entity in entities:
        areas = entity.areas or ("__none__",)
        for area in areas:
            grouped.setdefault(area, []).append(entity)
    return grouped


def _group_by_domain(
    entities: tuple[ExposedEntity, ...],
) -> dict[str, list[ExposedEntity]]:
    grouped: dict[str, list[ExposedEntity]] = {}
    for entity in entities:
        grouped.setdefault(entity.domain, []).append(entity)
    return grouped


def _dedup_names(names: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        text = _compact_spaces(str(name))
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _dedup_entities(entities: list[ExposedEntity]) -> list[ExposedEntity]:
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    result: list[ExposedEntity] = []
    for entity in entities:
        key = (entity.name, entity.domain, entity.areas)
        if key in seen:
            continue
        seen.add(key)
        result.append(entity)
    return result


def _aliases_for_name(name: str) -> tuple[str, ...]:
    compact = _compact_spaces(name)
    aliases = {compact}
    for part in re.split(r"[* ]+", compact):
        if part:
            aliases.add(part)
    return tuple(sorted(aliases))


def _split_areas(value: str) -> list[str]:
    return [area.strip() for area in re.split(r"[,，/、]", value) if area.strip()]


def _compact_spaces(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _clean_state_value(value: str) -> str:
    return _compact_spaces(value).strip("'\"")


def _normalize_query_text(text: str) -> str:
    normalized = str(text or "").strip().lower().replace("pm2.5", "pm25")
    return _TEXT_NORMALIZE_RE.sub("", normalized)


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(term in text for term in terms)
