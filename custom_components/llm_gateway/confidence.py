"""Pre-execution routing confidence and post-execution answer confidence checks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .capabilities import RouteDecision
    from .turn_loops import TurnLoopResult


@dataclass(frozen=True, slots=True)
class CalibrationConfig:
    """Tunable confidence thresholds and complexity penalties."""

    local_threshold: float = 0.65
    base_confidence: float = 0.94
    complexity_penalty: float = 0.62
    multi_area_penalty: float = 0.30
    multi_domain_penalty: float = 0.28
    low_coverage_penalty: float = 0.12
    min_long_query_chars: int = 22
    low_coverage_threshold: float = 0.24


DEFAULT_CALIBRATION_CONFIG = CalibrationConfig()
LOCAL_ROUTING_CONFIDENCE_THRESHOLD = DEFAULT_CALIBRATION_CONFIG.local_threshold
_MULTI_ITEM_COUNT = 2

_NORMALIZE_RE = re.compile(r"[\s《》「」『』“”\"'`·.。,:：，、_\-—!?！？]+")

_CLOCK_TIME_ZH_RE = re.compile(
    r"(现在几点|几点了|几点钟|当前时间|什么时间|现在时间|几点几分|今天几号|今天几月几号|今天星期几|今天周几)"
)
_CLOCK_TIME_EN_RE = re.compile(
    r"\b(?:what\s+time\s+is\s+it|what'?s\s+the\s+time|what\s+date\s+is\s+it|what\s+day\s+is\s+it)\b",
    re.IGNORECASE,
)
_HOME_DEVICE_GUARD_RE = re.compile(
    r"(开关|灯|空调|温控|温度|湿度|门锁|窗帘|风扇|天气|热水器|传感器)"
)

_AREA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "卧室 2",
        re.compile(
            r"卧室\s*[2二]|次卧|客卧|\bbedroom\s*2\b|\bsecond\s+bedroom\b",
            re.IGNORECASE,
        ),
    ),
    ("客厅 2", re.compile(r"客厅\s*[2二]")),
    ("主卧", re.compile(r"主卧|\bmaster\s+bedroom\b", re.IGNORECASE)),
    ("卧室", re.compile(r"卧室|\bbedroom\b", re.IGNORECASE)),
    ("客厅", re.compile(r"客厅|\bliving\s*room\b", re.IGNORECASE)),
    ("厨房", re.compile(r"厨房|\bkitchen\b", re.IGNORECASE)),
    ("餐厅", re.compile(r"餐厅|\bdining\s*room\b", re.IGNORECASE)),
    ("书房", re.compile(r"书房|\bstudy\b|\boffice\b", re.IGNORECASE)),
    (
        "卫生间",
        re.compile(r"卫生间|洗手间|厕所|\brestroom\b|\btoilet\b", re.IGNORECASE),
    ),
    ("阳台", re.compile(r"阳台|\bbalcony\b", re.IGNORECASE)),
    ("浴室", re.compile(r"浴室|\bbathroom\b", re.IGNORECASE)),
    ("玄关", re.compile(r"玄关|\bentryway\b|\bhallway\b", re.IGNORECASE)),
    ("走廊", re.compile(r"走廊|\bcorridor\b", re.IGNORECASE)),
)

_DOMAIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "temperature",
        re.compile(
            r"温度|几度|多少度|冷|(?<![电加散])热(?![水泵风量])|"
            r"\b(?:temp|temperature|degrees?|warm|hot|cold|cool)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "humidity",
        re.compile(r"湿度|潮湿|干燥|\b(?:humidity|humid|dry|stuffy)\b", re.IGNORECASE),
    ),
    (
        "air_quality",
        re.compile(r"空气质量|pm2\.?5|co2|tvoc|甲醛|\bair\s*quality\b", re.IGNORECASE),
    ),
    (
        "climate",
        re.compile(
            r"空调|暖气|温控|roommind|\b(?:ac|a/c|hvac|climate|thermostat|silent\s*mode)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "switch",
        re.compile(
            r"开关|插座|电热毯|度假模式|静音|"
            r"\b(?:switch(?:es)?|plug|outlet|vacation\s*mode|silent)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "light",
        re.compile(r"灯|照明|\b(?:light|lights|lamp|brightness)\b", re.IGNORECASE),
    ),
    ("fan", re.compile(r"风扇|循环扇|\bfans?\b", re.IGNORECASE)),
    (
        "cover",
        re.compile(r"窗帘|卷帘|\b(?:curtains?|blinds?|covers?)\b", re.IGNORECASE),
    ),
    ("lock", re.compile(r"门锁|门禁|\blocks?\b", re.IGNORECASE)),
    (
        "media_player",
        re.compile(r"音箱|播放器|homepod|电视|\b(?:speaker|tv|media)\b", re.IGNORECASE),
    ),
    ("water_heater", re.compile(r"热水器|\bwater\s*heater\b", re.IGNORECASE)),
)

_QUERY_SLOT_RE = re.compile(
    r"(状态|开着吗|关着吗|开了吗|关了吗|开启了吗|开没开|关没关|"
    r"是多少|有多少|哪些|几个|哪里|怎么样|如何|是不是|吗|呢)"
)

_COMPLEX_REASONING_RE = re.compile(
    r"(对比|比较|相比|区别|差异|差多少|相差|温差|温度差|为什么|为啥|原因|建议|推荐|分析|评估|诊断|"
    r"总结|汇总|解释一下|分别|哪个更|哪一个更|哪个房间|哪屋|"
    r"(?<!调到)(?<!开到)(?<!设到)(?:最冷|最热|最干|最潮|最高|最低|最亮|最暗|最吵|最省电)|"
    r"更冷|更热|更干|更潮|适合|值得|"
    r"要做自动化|做个自动化|怎么(?:设置|配置|调|办|处理|解决)|"
    r"还是.{1,10}(?:好|更|合适|省电)|应该.{1,12}还是|"
    r"哪个.{0,4}(?:忘关|没关|开着|耗电)|都(?:开着|关着|打开|关闭)|"
    r"如果.{0,16}(?:就|怎么|要)|"
    r"除了.{1,10}(?:以外|外|都|别|其他|其余)|"
    r"有点闷|太闷了|太暗了|太吵了|好冷啊|好热啊|太冷了|太热了|"
    r"老是响|一直响|滴滴滴|烦死了|准备睡觉|要睡了|刚回家|要出门|"
    r"^(?:那|还有).{1,12}呢[？?]?$|刚才那个|"
    r"\b(?:compare|comparison|difference|why|reason|recommend|suggest|advice|"
    r"analyze|analyse|diagnose|summarize|explain|except|"
    r"hottest|coldest|warmest|driest|humidest|loudest|brightest|"
    r"which\s+is\s+(?:better|colder|warmer|hotter|drier|more)|"
    r"which\s+(?:light|switch|room|ac|device)|both\s+(?:on|off)|"
    r"too\s+(?:hot|cold|loud|dark|humid|stuffy)|beeping|going\s+to\s+bed|"
    r"what\s+about|"
    r"how\s+(?:do\s+i|to)\s+(?:set\s+up|configure|automate)|should\s+i)\b)",
    re.IGNORECASE,
)

_MID_COMPLEXITY_SIGNALS = frozenset(
    {"分析", "评估", "诊断", "analyze", "analyse", "diagnose"}
)

_COMPATIBLE_DOMAIN_PAIRS = frozenset(
    {
        frozenset({"temperature", "climate"}),
        frozenset({"temperature", "humidity"}),
        frozenset({"temperature", "air_quality"}),
        frozenset({"humidity", "air_quality"}),
        frozenset({"climate", "switch"}),
        frozenset({"media_player", "switch"}),
    }
)


@dataclass(frozen=True, slots=True)
class RoutingConfidence:
    """Structured pre-execution routing confidence and complexity assessment."""

    score: float
    slot_coverage: float
    complexity_penalty: float
    distinct_areas: tuple[str, ...]
    distinct_domains: tuple[str, ...]
    complexity_signals: tuple[str, ...]
    should_escalate_to_llm: bool
    recommended_route: Literal["local", "fast", "mid"]
    escalation_reason: str

    def as_dict(self) -> dict[str, object]:
        """Serialize routing confidence metrics for diagnostic traces."""
        return {
            "score": self.score,
            "slot_coverage": self.slot_coverage,
            "complexity_penalty": self.complexity_penalty,
            "distinct_areas": list(self.distinct_areas),
            "distinct_domains": list(self.distinct_domains),
            "complexity_signals": list(self.complexity_signals),
            "should_escalate_to_llm": self.should_escalate_to_llm,
            "recommended_route": self.recommended_route,
            "escalation_reason": self.escalation_reason,
        }


@dataclass(frozen=True, slots=True)
class AnswerConfidence:
    """Post-execution confidence verdict for a local deterministic QA pair."""

    score: float
    answerable: bool
    target_covered: bool
    should_escalate_to_llm: bool
    escalation_reason: str

    def as_dict(self) -> dict[str, object]:
        """Serialize answer confidence metrics for diagnostic traces."""
        return {
            "score": self.score,
            "answerable": self.answerable,
            "target_covered": self.target_covered,
            "should_escalate_to_llm": self.should_escalate_to_llm,
            "escalation_reason": self.escalation_reason,
        }


def is_clock_time_query(text: str) -> bool:
    """Return True for standalone clock or calendar queries without device targets."""
    value = str(text or "").strip()
    if not value or _HOME_DEVICE_GUARD_RE.search(value):
        return False
    return bool(_CLOCK_TIME_ZH_RE.search(value) or _CLOCK_TIME_EN_RE.search(value))


def extract_distinct_areas(text: str) -> tuple[str, ...]:
    """Return distinct room names mentioned in text order without double-counting."""
    remaining = str(text or "")
    hits: list[tuple[int, str]] = []
    for canonical, pattern in _AREA_PATTERNS:
        while m := pattern.search(remaining):
            start, end = m.span()
            hits.append((start, canonical))
            remaining = remaining[:start] + (" " * (end - start)) + remaining[end:]
    hits.sort(key=lambda item: item[0])
    return tuple(dict.fromkeys(canonical for _start, canonical in hits))


def extract_distinct_domains(text: str) -> tuple[str, ...]:
    """Return distinct home device/metric domains mentioned in *text*."""
    value = str(text or "")
    matched: list[str] = []
    for domain, pattern in _DOMAIN_PATTERNS:
        if pattern.search(value):
            matched.append(domain)
    return tuple(matched)


def _compute_slot_coverage(text: str) -> float:
    normalized = _NORMALIZE_RE.sub("", str(text or "").casefold())
    if not normalized:
        return 0.0
    consumed = 0
    remaining = str(text or "")
    for _canonical, pattern in _AREA_PATTERNS:
        while m := pattern.search(remaining):
            start, end = m.span()
            consumed += len(_NORMALIZE_RE.sub("", m.group(0)))
            remaining = remaining[:start] + (" " * (end - start)) + remaining[end:]
    for _domain, pattern in _DOMAIN_PATTERNS:
        for m in pattern.finditer(remaining):
            consumed += len(_NORMALIZE_RE.sub("", m.group(0)))
    for m in _QUERY_SLOT_RE.finditer(str(text or "")):
        consumed += len(_NORMALIZE_RE.sub("", m.group(0)))
    ratio = min(1.0, consumed / max(1, len(normalized)))
    return round(max(0.25, ratio), 3)


def assess_routing_confidence(
    text: str,
    *,
    base_confidence: float | None = None,
    allow_multi_area: bool = False,
    config: CalibrationConfig = DEFAULT_CALIBRATION_CONFIG,
) -> RoutingConfidence:
    """Measure pre-execution routing confidence and decide whether an LLM is needed."""
    value = str(text or "").strip()
    effective_base = (
        config.base_confidence if base_confidence is None else base_confidence
    )
    distinct_areas = extract_distinct_areas(value)
    distinct_domains = extract_distinct_domains(value)
    complexity_signals = tuple(
        dict.fromkeys(m.group(0).strip() for m in _COMPLEX_REASONING_RE.finditer(value))
    )

    complexity_penalty = 0.0
    reasons: list[str] = []
    if complexity_signals:
        complexity_penalty += config.complexity_penalty
        reasons.append("complexity_signals")
    if not allow_multi_area and len(distinct_areas) >= _MULTI_ITEM_COUNT:
        complexity_penalty += config.multi_area_penalty
        reasons.append("multi_area")
    if (
        len(distinct_domains) >= _MULTI_ITEM_COUNT
        and frozenset(distinct_domains) not in _COMPATIBLE_DOMAIN_PAIRS
    ):
        complexity_penalty += config.multi_domain_penalty
        reasons.append("multi_domain")

    slot_coverage = _compute_slot_coverage(value)
    normalized = _NORMALIZE_RE.sub("", value.casefold())
    residual_penalty = 0.0
    clean_single_target = (
        bool(distinct_areas) and bool(distinct_domains) and not reasons
    )
    if (
        not clean_single_target
        and len(normalized) >= config.min_long_query_chars
        and slot_coverage < config.low_coverage_threshold
    ):
        residual_penalty = config.low_coverage_penalty
        reasons.append("low_slot_coverage")

    score = round(
        max(0.0, min(1.0, effective_base - complexity_penalty - residual_penalty)),
        3,
    )
    should_escalate = score < config.local_threshold

    recommended_route: Literal["local", "fast", "mid"] = "local"
    if should_escalate:
        lowered_signals = {sig.casefold() for sig in complexity_signals}
        if lowered_signals & _MID_COMPLEXITY_SIGNALS:
            recommended_route = "mid"
        else:
            recommended_route = "fast"

    return RoutingConfidence(
        score=score,
        slot_coverage=slot_coverage,
        complexity_penalty=round(complexity_penalty, 3),
        distinct_areas=distinct_areas,
        distinct_domains=distinct_domains,
        complexity_signals=complexity_signals,
        should_escalate_to_llm=should_escalate,
        recommended_route=recommended_route,
        escalation_reason=",".join(reasons),
    )


def evaluate_local_answer_confidence(
    route_decision: RouteDecision,
    loop_result: TurnLoopResult,
) -> AnswerConfidence:
    """Measure post-execution confidence for a local live-context QA pair."""
    verdict = loop_result.outcome_verdict or {}
    answerable = bool(verdict.get("answerable", loop_result.status == "complete"))
    target_covered = bool(verdict.get("target_covered", answerable))

    if loop_result.status == "complete" and answerable and target_covered:
        return AnswerConfidence(
            score=1.0,
            answerable=True,
            target_covered=True,
            should_escalate_to_llm=False,
            escalation_reason="",
        )

    score = 0.25 if target_covered else 0.0
    should_escalate = (
        route_decision.task_type == "home_state"
        and loop_result.stop_reason == "no_renderable_state"
    )
    reason = loop_result.stop_reason if should_escalate else ""
    return AnswerConfidence(
        score=score,
        answerable=answerable,
        target_covered=target_covered,
        should_escalate_to_llm=should_escalate,
        escalation_reason=reason,
    )
