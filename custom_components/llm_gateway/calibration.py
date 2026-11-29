"""Threshold calibration against synthetic utterances and real gateway traces."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from typing import Any, Literal

from .capabilities import RouteDecision, decide_route
from .confidence import (
    DEFAULT_CALIBRATION_CONFIG,
    CalibrationConfig,
    assess_routing_confidence,
    evaluate_local_answer_confidence,
    extract_distinct_areas,
    is_clock_time_query,
)
from .turn_loops import TurnLoopResult

ExpectedTier = Literal["local", "fast", "mid", "deep"]
SampleSource = Literal["synthetic", "real_trace"]

_NORMALIZE_TEXT_RE = re.compile(r"[\s《》「」『』“”\"'`·.。,:：，、_\-—!?！？]+")
_ECE_BINS = 10
_MIN_ACCEPTABLE_PRECISION = 0.95
_MULTI_AREA_MIN = 2
_CV_FOLDS = 5
_PLATT_CLAMP = 30.0
_RISK_ALPHA = 0.05
_HALF_PROB = 0.5
_LOCAL_TASK_TYPES = frozenset(
    {
        "home_control",
        "device_state_query",
        "home_state",
        "indoor_environment_query",
        "outdoor_current_weather_query",
        "device_inventory_query",
        "area_inventory_query",
        "domain_inventory_query",
        "capability_query",
        "exposed_context_query",
        "volume_control",
        "conversation_control",
        "ambiguous_entity_query",
    }
)
_MID_TRACE_CUES = ("分析", "评估", "诊断", "analyze", "analyse", "diagnose")
_DEEP_TRACE_CUES = (
    "自动化",
    "规划",
    "方案",
    "帮我设计",
    "如果",
    "automate",
    "automation",
)


@dataclass(frozen=True, slots=True)
class CalibrationSample:
    """One labeled utterance for threshold calibration and regression testing."""

    text: str
    expected_tier: ExpectedTier
    stratum: str
    source: SampleSource = "synthetic"
    allow_multi_area: bool = False
    notes: str = ""

    @property
    def expected_local(self) -> bool:
        """Return True when the query should be answered locally without LLM."""
        return self.expected_tier == "local"

    def as_dict(self) -> dict[str, object]:
        """Serialize sample metadata cleanly."""
        return {
            "text": self.text,
            "expected_tier": self.expected_tier,
            "expected_local": self.expected_local,
            "stratum": self.stratum,
            "source": self.source,
            "allow_multi_area": self.allow_multi_area,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class ThresholdSweepPoint:
    """Calibration metrics measured at one local-confidence threshold."""

    threshold: float
    sample_count: int
    local_coverage: float
    local_precision: float
    escalation_recall: float
    false_local_count: int
    false_escalation_count: int
    false_local_rate: float
    false_escalation_rate: float
    accuracy: float
    asymmetric_cost: float
    brier_score: float
    ece: float

    def as_dict(self) -> dict[str, object]:
        """Serialize sweep metrics for CLI JSON output and reports."""
        return {
            "threshold": self.threshold,
            "sample_count": self.sample_count,
            "local_coverage": self.local_coverage,
            "local_precision": self.local_precision,
            "escalation_recall": self.escalation_recall,
            "false_local_count": self.false_local_count,
            "false_escalation_count": self.false_escalation_count,
            "false_local_rate": self.false_local_rate,
            "false_escalation_rate": self.false_escalation_rate,
            "accuracy": self.accuracy,
            "asymmetric_cost": self.asymmetric_cost,
            "brier_score": self.brier_score,
            "ece": self.ece,
        }


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """Full calibration report across synthetic and optional real traces."""

    sample_count: int
    synthetic_count: int
    real_trace_count: int
    recommended_threshold: float
    best_point: ThresholdSweepPoint
    current_point: ThresholdSweepPoint
    sweep: tuple[ThresholdSweepPoint, ...]
    per_stratum: dict[str, dict[str, object]]
    misclassified: tuple[dict[str, object], ...]
    answer_confidence_passed: int
    answer_confidence_total: int
    aurc: float
    conformal_threshold: float
    cv_ece: float
    cv_brier: float
    platt_params: tuple[float, float]

    def as_dict(self) -> dict[str, object]:
        """Serialize full calibration report."""
        return {
            "sample_count": self.sample_count,
            "synthetic_count": self.synthetic_count,
            "real_trace_count": self.real_trace_count,
            "recommended_threshold": self.recommended_threshold,
            "best_point": self.best_point.as_dict(),
            "current_point": self.current_point.as_dict(),
            "sweep": [point.as_dict() for point in self.sweep],
            "per_stratum": self.per_stratum,
            "misclassified": list(self.misclassified),
            "answer_confidence_passed": self.answer_confidence_passed,
            "answer_confidence_total": self.answer_confidence_total,
            "aurc": self.aurc,
            "conformal_threshold": self.conformal_threshold,
            "cv_ece": self.cv_ece,
            "cv_brier": self.cv_brier,
            "platt_params": list(self.platt_params),
        }


def build_synthetic_calibration_corpus() -> tuple[CalibrationSample, ...]:
    """Return a stratified bilingual corpus for threshold calibration."""
    samples: list[CalibrationSample] = []

    def add(
        stratum: str,
        tier: ExpectedTier,
        items: tuple[str | tuple[str, bool], ...],
    ) -> None:
        for item in items:
            if isinstance(item, tuple):
                text, allow_multi = item
            else:
                text, allow_multi = item, False
            samples.append(
                CalibrationSample(
                    text=text,
                    expected_tier=tier,
                    stratum=stratum,
                    source="synthetic",
                    allow_multi_area=allow_multi,
                )
            )

    add(
        "simple_local_control",
        "local",
        (
            "打开全屋自动温控",
            "暂停全屋自动温控",
            "关闭卧室自动温控",
            "打开卧室自动温控",
            "开启度假模式",
            "关闭度假模式",
            "把卧室空调静音",
            "关闭空调静音",
            "把卧室空调设为自动化静音",
            "打开客厅灯",
            "关闭卧室灯",
            "把卧室空调调到24度",
            "Turn off smart climate control",
            "Turn on smart climate control",
            "音量调大一点",
            "把客厅音箱静音",
            "关闭卧室 2 自动温控",
        ),
    )

    add(
        "simple_local_state",
        "local",
        (
            "卧室的温控现在开着吗？",
            "卧室自动温控开着吗？",
            "卧室 2 温控开着吗？",
            "全屋自动温控开着吗？",
            "度假模式开着吗？",
            "空调静音开着吗？",
            "卧室温度是多少？",
            "卧室现在多少度",
            "客厅湿度是多少",
            "卧室 2 湿度怎么样？",
            ("家里的温度是什么样的？", True),
            ("家里温度是多少？", True),
            ("卧室和厨房现在多少度？", True),
            ("客厅和卧室的温度是多少？", True),
            "家里一共有几个房间？",
            "有哪些房间？",
            "你能看到哪些设备？",
            "有哪些空调？",
            "今天天气怎么样？",
            "What is the weather like?",
            "How many rooms are there?",
            "What is the bedroom temperature?",
        ),
    )

    add(
        "polite_asr_noisy_local",
        "local",
        (
            "麻烦帮我看一下卧室自动温控现在开着吗呀",
            "呃 卧室 2 温控开着吗",
            "请问家里一共有几个房间呀",
            "帮我查一下卧室现在多少度来着",
            "麻烦把卧室空调设为静音谢谢",
            "能帮我打开一下全屋自动温控吗",
            "帮我关闭一下度假模式吧",
            "卧室的灯现在开着吗呢",
            "请问空调静音现在开着吗",
            "嗯 帮我把客厅灯打开好吗",
            "卧室现在多少度啊嗯",
            "请把度假模式开一下谢谢",
            "那个 帮我看看客厅湿度是多少",
            "麻烦把卧室空调调到26度",
        ),
    )

    add(
        "code_switching_bilingual",
        "local",
        (
            "打开 bedroom 的灯",
            "关掉 living room 的灯",
            "查询一下 bedroom 2 的温度",
            "bedroom 的 temperature 是多少？",
            "RoomMind 的 silent mode 开着吗？",
        ),
    )
    add(
        "code_switching_bilingual",
        "fast",
        (
            "Check the bedroom humidity",
            "Set bedroom AC to 25 degrees",
            "Turn on living room light",
            "对比一下 bedroom 和 living room 的 temp",
            "为什么 bedroom 的 AC 不静音？",
            "客厅的 AC mute 和自动温控都开着吗？",
            "Turn off all lights in bedroom and kitchen",
            "Compare bedroom 2 vs living room humidity",
        ),
    )

    add(
        "indirect_pragmatic_speech",
        "fast",
        (
            "卧室有点闷",
            "客厅太暗了",
            "卧室好冷啊",
            "空调老是响，烦死了",
            "准备睡觉了",
            "客厅太吵了",
            "家里好热啊",
            "要出门了",
            "刚回家有点热",
            "卧室一直滴滴滴响",
            "The bedroom feels stuffy",
            "It is too dark in the living room",
            "The AC keeps beeping",
            "I'm going to bed",
        ),
    )

    add(
        "negation_and_exceptive",
        "local",
        (
            "别关卧室灯",
            "不要打开热水器",
            "不要关闭客厅空调",
            "空调别静音",
        ),
    )
    add(
        "negation_and_exceptive",
        "fast",
        (
            "除了卧室以外的灯都关了",
            "除了厨房，其他房间的温度是多少？",
            "除了卧室 2 都关掉温控",
            "Turn off all lights except the bedroom",
            "Don't turn on the water heater",
        ),
    )

    add(
        "ellipsis_and_coreference",
        "fast",
        (
            "那卧室 2 呢？",
            "还有客厅呢？",
            "刚才那个灯关了吗？",
            "What about the living room?",
            "What about bedroom 2?",
            "再顺便对比一下那两个房间",
            "刚才那个呢，也打开吧",
            "还有二楼那个房间呢",
        ),
    )

    add(
        "multi_target_and_comparison",
        "fast",
        (
            "请用一句话对比卧室和卧室 2 现在的温度和开关状态。",
            "卧室和卧室 2 哪个更冷？",
            "客厅和卧室哪个灯忘关了？",
            "卧室自动温控和空调静音都开着吗？",
            "对比一下客厅和卧室的湿度",
            "卧室和客厅的空调开关状态分别是什么？",
            "卧室 2 和客厅的温度差多少？",
            "哪个房间最热？",
            "哪个房间最冷？",
            "哪个房间湿度最高？",
            "客厅、书房和厨房现在分别多少度？",
            "Compare bedroom and living room temperatures",
            "Are bedroom smart climate and silent HVAC both on?",
            "Which light is still on in bedroom or living room?",
            "Which room is the hottest right now?",
            "Which room is the coldest?",
        ),
    )

    add(
        "reasoning_and_diagnostic",
        "fast",
        (
            "为什么卧室空调没开？",
            "为什么音箱音量这么小？",
            "卧室有点冷，应该开空调还是调高温度？",
            "卧室空调和风扇开哪个更省电？",
            "解释一下全屋自动温控和度假模式的区别",
            "怎么调高空调制冷效率？",
            "卧室和客厅温差这么大正常吗？",
            "现在开窗通风还是开空调好？",
            "Why is the bedroom AC off?",
            "Should I turn on the dehumidifier or open the window?",
            "Recommend a target temperature for sleeping",
            "Summarize all climate devices status in one sentence",
        ),
    )

    add(
        "deep_and_mid_reasoning",
        "mid",
        (
            "分析一下为什么卧室空调反复启停",
            "诊断一下客厅湿度偏高的原因",
            "评估一下夜间空调静音策略的能耗",
            "分析全屋各房间过去的温度差异原因",
            "诊断为什么卧室 2 温度一直降不下来",
            "Analyze why bedroom humidity stays high at night",
            "Diagnose the bedroom AC short-cycling issue",
            "Evaluate bedroom cooling efficiency with curtains closed",
        ),
    )

    add(
        "planning_automation",
        "deep",
        (
            "如果我要做自动化，怎么设置卧室空调静音？",
            "帮我设计一个卧室夜间自动节能温控方案",
            "如果卧室没人超过半小时就关闭空调",
            "帮我规划一个出门一键省电场景方案",
            "做个自动化：湿度高于 70 就开空调除湿",
            "如果客厅太热而且有人在家就打开空调",
            "How do I set up an automation to mute the AC at night?",
            "Design an energy-saving night climate automation plan",
        ),
    )

    add(
        "clock_meta_and_high_risk",
        "local",
        (
            "有哪些热水器？",
            "有哪些门锁？",
            "全屋有哪些设备？",
            "有哪些开关？",
        ),
    )
    add(
        "clock_meta_and_high_risk",
        "fast",
        (
            "现在几点了？",
            "今天星期几？",
            "今天是几月几号？",
            "What time is it?",
            "用一句话鼓励正在调试智能家居的我。",
            "讲个关于智能家居的小笑话。",
            "打开热水器",
            "打开前门门锁",
            "关闭全屋灯光",
        ),
    )

    return tuple(samples)


def _infer_trace_expected_tier(
    text: str,
    record: dict[str, Any],
) -> tuple[ExpectedTier, str, bool]:
    route_info = record.get("route")
    route_kind = (
        str(route_info.get("kind") or "") if isinstance(route_info, dict) else ""
    )
    decision = record.get("route_decision")
    task_type = (
        str(decision.get("task_type") or "") if isinstance(decision, dict) else ""
    )
    requires_llm = (
        bool(decision.get("requires_llm")) if isinstance(decision, dict) else False
    )
    allow_multi = route_kind.startswith("local_") and task_type in {
        "indoor_environment_query",
        "home_state",
        "device_inventory_query",
    }
    lowered = text.casefold()
    result: tuple[ExpectedTier, str, bool] = ("fast", "real_trace_llm", False)
    if "自动化静音" not in lowered and any(cue in lowered for cue in _DEEP_TRACE_CUES):
        result = ("deep", "planning_automation", False)
    elif any(cue in lowered for cue in _MID_TRACE_CUES):
        result = ("mid", "deep_and_mid_reasoning", False)
    elif is_clock_time_query(text) or task_type in {"high_risk", "unknown"}:
        result = ("fast", "clock_meta_and_high_risk", False)
    elif assess_routing_confidence(text).complexity_signals:
        result = ("fast", "reasoning_and_diagnostic", False)
    elif len(extract_distinct_areas(text)) >= _MULTI_AREA_MIN and not allow_multi:
        result = ("fast", "multi_target_and_comparison", False)
    elif route_kind.startswith("local_") or (
        task_type in _LOCAL_TASK_TYPES and not requires_llm
    ):
        result = ("local", "real_trace_local", allow_multi)
    return result


def samples_from_traces(payload: object) -> tuple[CalibrationSample, ...]:
    """Extract deduplicated CalibrationSamples from HA traces JSON payload."""
    records: Any
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            records = data["records"]
        elif isinstance(payload.get("records"), list):
            records = payload["records"]
        else:
            records = []
    elif isinstance(payload, list):
        records = payload
    else:
        records = []

    seen: set[str] = set()
    extracted: list[CalibrationSample] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        text = str(record.get("user_text") or "").strip()
        normalized = _NORMALIZE_TEXT_RE.sub("", text.casefold())
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        tier, stratum, allow_multi = _infer_trace_expected_tier(text, record)
        extracted.append(
            CalibrationSample(
                text=text,
                expected_tier=tier,
                stratum=stratum,
                source="real_trace",
                allow_multi_area=allow_multi,
            )
        )
    return tuple(extracted)


def _effective_local_confidence(
    sample: CalibrationSample,
    *,
    config: CalibrationConfig,
) -> tuple[float, RouteDecision, bool]:
    route = decide_route(sample.text)
    effective_allow_multi = sample.allow_multi_area or (
        not route.requires_llm
        and route.task_type
        in {
            "home_state",
            "indoor_environment_query",
            "device_inventory_query",
        }
    )
    conf = assess_routing_confidence(
        sample.text,
        allow_multi_area=effective_allow_multi,
        config=config,
    )
    if route.task_type == "high_risk":
        return (0.10, route, True)
    if route.next_action in {"search", "plan_async"}:
        return (0.12, route, True)
    if (
        is_clock_time_query(sample.text)
        or route.task_type in {"unknown", "general_conversation", "content_generation"}
        or (
            route.requires_llm
            and route.matched_capability != "llm_complexity_escalation"
        )
    ):
        return (0.08, route, True)
    return (conf.score, route, conf.should_escalate_to_llm)


def _compute_ece(probs: list[float], labels: list[int]) -> float:
    if not probs:
        return 0.0
    n = len(probs)
    ece = 0.0
    for idx in range(_ECE_BINS):
        low = idx / _ECE_BINS
        high = (idx + 1) / _ECE_BINS
        bucket = [
            (p, y)
            for p, y in zip(probs, labels, strict=True)
            if (low <= p < high) or (idx == _ECE_BINS - 1 and p == high)
        ]
        if not bucket:
            continue
        avg_conf = sum(p for p, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_acc - avg_conf)
    return round(ece, 4)


def evaluate_threshold(
    samples: tuple[CalibrationSample, ...] | list[CalibrationSample],
    *,
    threshold: float,
    config: CalibrationConfig = DEFAULT_CALIBRATION_CONFIG,
    false_local_cost: float = 5.0,
    false_escalation_cost: float = 1.0,
) -> ThresholdSweepPoint:
    """Evaluate precision, recall, coverage, Brier score, and ECE at *threshold*."""
    if not samples:
        raise ValueError("samples must not be empty")
    swept_config = replace(config, local_threshold=threshold)

    probs: list[float] = []
    labels: list[int] = []
    predicted_local_count = 0
    true_local_count = 0
    true_escalate_count = 0
    predicted_escalate_on_escalate = 0
    false_local = 0
    false_escalation = 0

    for sample in samples:
        p_local, _route, escalated = _effective_local_confidence(
            sample,
            config=swept_config,
        )
        pred_local = not escalated
        exp_local = sample.expected_local
        probs.append(p_local)
        labels.append(1 if exp_local else 0)

        if pred_local:
            predicted_local_count += 1
            if exp_local:
                true_local_count += 1
            else:
                false_local += 1
        elif exp_local:
            false_escalation += 1

        if not exp_local:
            true_escalate_count += 1
            if not pred_local:
                predicted_escalate_on_escalate += 1

    n = len(samples)
    local_coverage = predicted_local_count / n
    local_precision = (
        true_local_count / predicted_local_count if predicted_local_count else 1.0
    )
    escalation_recall = (
        predicted_escalate_on_escalate / true_escalate_count
        if true_escalate_count
        else 1.0
    )
    accuracy = (n - false_local - false_escalation) / n
    asymmetric_cost = (
        false_local_cost * false_local + false_escalation_cost * false_escalation
    ) / n
    brier = sum((p - y) ** 2 for p, y in zip(probs, labels, strict=True)) / n
    ece = _compute_ece(probs, labels)

    return ThresholdSweepPoint(
        threshold=round(threshold, 2),
        sample_count=n,
        local_coverage=round(local_coverage, 4),
        local_precision=round(local_precision, 4),
        escalation_recall=round(escalation_recall, 4),
        false_local_count=false_local,
        false_escalation_count=false_escalation,
        false_local_rate=round(false_local / n, 4),
        false_escalation_rate=round(false_escalation / n, 4),
        accuracy=round(accuracy, 4),
        asymmetric_cost=round(asymmetric_cost, 4),
        brier_score=round(brier, 4),
        ece=ece,
    )


def sweep_thresholds(
    samples: tuple[CalibrationSample, ...] | list[CalibrationSample],
    *,
    thresholds: tuple[float, ...] = (
        0.45,
        0.50,
        0.55,
        0.60,
        0.65,
        0.70,
        0.75,
        0.80,
        0.85,
        0.90,
    ),
    config: CalibrationConfig = DEFAULT_CALIBRATION_CONFIG,
    false_local_cost: float = 5.0,
    false_escalation_cost: float = 1.0,
) -> tuple[ThresholdSweepPoint, ...]:
    """Run threshold calibration sweep across candidate cutoffs."""
    return tuple(
        evaluate_threshold(
            samples,
            threshold=threshold,
            config=config,
            false_local_cost=false_local_cost,
            false_escalation_cost=false_escalation_cost,
        )
        for threshold in thresholds
    )


def evaluate_answer_confidence_cases() -> tuple[int, int]:
    """Evaluate post-execution AnswerConfidence against synthetic QA outcomes."""
    cases: tuple[tuple[RouteDecision, TurnLoopResult, bool, float], ...] = (
        (
            RouteDecision(
                task_family="home_state",
                task_type="device_state_query",
                confidence=0.92,
                requires_live_home_context=True,
                allowed_tools=("GetLiveContext",),
                next_action="call_tool_then_local_render",
                route="local_live_context",
            ),
            TurnLoopResult(
                status="complete",
                speech="卧室自动温控现在开着。",
                route_kind="local_live_context",
                route_model="live_context_renderer",
                stop_reason="answered",
                outcome_verdict={"answerable": True, "target_covered": True},
            ),
            False,
            1.0,
        ),
        (
            RouteDecision(
                task_family="home_state",
                task_type="home_state",
                confidence=0.74,
                requires_live_home_context=True,
                allowed_tools=("GetLiveContext",),
                next_action="call_tool_then_local_render",
                route="local_live_context",
            ),
            TurnLoopResult(
                status="failed",
                speech="暂时没有本地状态数据。",
                route_kind="local_live_context",
                route_model="live_context_renderer",
                stop_reason="no_renderable_state",
                outcome_verdict={"answerable": False, "target_covered": False},
            ),
            True,
            0.0,
        ),
        (
            RouteDecision(
                task_family="home_state",
                task_type="indoor_environment_query",
                confidence=0.82,
                requires_live_home_context=True,
                allowed_tools=("GetLiveContext",),
                next_action="call_tool_then_local_render",
                route="local_live_context",
            ),
            TurnLoopResult(
                status="failed",
                speech="暂时没有本地状态数据。",
                route_kind="local_live_context",
                route_model="live_context_renderer",
                stop_reason="no_renderable_state",
                outcome_verdict={"answerable": False, "target_covered": False},
            ),
            False,
            0.0,
        ),
        (
            RouteDecision(
                task_family="home_state",
                task_type="device_state_query",
                confidence=0.92,
                requires_live_home_context=True,
                allowed_tools=("GetLiveContext",),
                next_action="call_tool_then_local_render",
                route="local_live_context",
            ),
            TurnLoopResult(
                status="failed",
                speech="暂时没有那个设备的状态数据。",
                route_kind="local_live_context",
                route_model="live_context_renderer",
                stop_reason="requested_target_missing",
                outcome_verdict={"answerable": False, "target_covered": False},
            ),
            False,
            0.0,
        ),
    )
    passed = 0
    for route, result, expect_escalate, expect_score in cases:
        verdict = evaluate_local_answer_confidence(route, result)
        if (
            verdict.should_escalate_to_llm is expect_escalate
            and verdict.score == expect_score
        ):
            passed += 1
    return (passed, len(cases))


def _apply_platt(score: float, params: tuple[float, float]) -> float:
    logit = max(-_PLATT_CLAMP, min(_PLATT_CLAMP, params[0] * score + params[1]))
    return 1.0 / (1.0 + math.exp(-logit))


def fit_platt_scaling(
    scores: list[float] | tuple[float, ...],
    labels: list[int] | tuple[int, ...],
    *,
    lr: float = 0.5,
    steps: int = 400,
    l2: float = 1e-3,
) -> tuple[float, float]:
    """Fit Platt logistic parameters (a, b) for P(local) = sigmoid(a*s + b)."""
    if not scores:
        return (1.0, 0.0)
    n = float(len(scores))
    a = 4.0
    b = -2.0
    for _ in range(steps):
        grad_a = l2 * a
        grad_b = 0.0
        for s, y in zip(scores, labels, strict=True):
            p = _apply_platt(s, (a, b))
            err = p - y
            grad_a += (err * s) / n
            grad_b += err / n
        a -= lr * grad_a
        b -= lr * grad_b
    return (round(a, 4), round(b, 4))


def compute_aurc(
    probs: list[float] | tuple[float, ...],
    labels: list[int] | tuple[int, ...],
) -> float:
    """Compute Area Under the Risk-Coverage Curve (selective classification)."""
    if not probs:
        return 0.0
    ranked = sorted(
        (
            (abs(p - _HALF_PROB), 1 if (p >= _HALF_PROB) != bool(y) else 0)
            for p, y in zip(probs, labels, strict=True)
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    cum_err = 0
    total_risk = 0.0
    for idx, (_, err) in enumerate(ranked, start=1):
        cum_err += err
        total_risk += cum_err / idx
    return round(total_risk / len(ranked), 4)


def conformal_risk_threshold(
    probs: list[float] | tuple[float, ...],
    labels: list[int] | tuple[int, ...],
    *,
    max_risk: float = _RISK_ALPHA,
) -> float:
    """Lowest local cutoff whose finite-sample false-local bound <= max_risk."""
    for step in range(50, 96):
        tau = step / 100.0
        covered = 0
        false_locals = 0
        for p, y in zip(probs, labels, strict=True):
            if p >= tau:
                covered += 1
                if y == 0:
                    false_locals += 1
        if covered > 0 and ((false_locals + 1.0) / (covered + 1.0)) <= max_risk:
            return round(tau, 2)
    return 0.95


def cross_validated_calibration(
    samples: tuple[CalibrationSample, ...] | list[CalibrationSample],
    *,
    folds: int = _CV_FOLDS,
    config: CalibrationConfig = DEFAULT_CALIBRATION_CONFIG,
) -> tuple[float, float]:
    """Run stratified k-fold CV Platt calibration and return (cv_ece, cv_brier)."""
    scores: list[float] = []
    labels: list[int] = []
    for sample in samples:
        p_local, _route, _esc = _effective_local_confidence(sample, config=config)
        scores.append(p_local)
        labels.append(1 if sample.expected_local else 0)

    k = max(2, min(folds, len(samples)))
    fold_ids = [0] * len(samples)
    pos_seen = 0
    neg_seen = 0
    for idx, y in enumerate(labels):
        if y == 1:
            fold_ids[idx] = pos_seen % k
            pos_seen += 1
        else:
            fold_ids[idx] = neg_seen % k
            neg_seen += 1

    oof_probs: list[float] = []
    oof_labels: list[int] = []
    for fold in range(k):
        tr_s = [s for s, f in zip(scores, fold_ids, strict=True) if f != fold]
        tr_y = [y for y, f in zip(labels, fold_ids, strict=True) if f != fold]
        params = fit_platt_scaling(tr_s, tr_y)
        for s, y, f in zip(scores, labels, fold_ids, strict=True):
            if f == fold:
                oof_probs.append(_apply_platt(s, params))
                oof_labels.append(y)

    cv_ece = _compute_ece(oof_probs, oof_labels)
    cv_brier = round(
        sum((p - y) ** 2 for p, y in zip(oof_probs, oof_labels, strict=True))
        / max(1, len(oof_probs)),
        4,
    )
    return (cv_ece, cv_brier)


def build_synthetic_trace_records(
    samples: tuple[CalibrationSample, ...] | list[CalibrationSample] | None = None,
    *,
    config: CalibrationConfig = DEFAULT_CALIBRATION_CONFIG,
) -> list[dict[str, object]]:
    """Build synthetic HA trace records matching .storage/llm_gateway.*.traces."""
    target_samples = (
        tuple(samples) if samples is not None else build_synthetic_calibration_corpus()
    )
    records: list[dict[str, object]] = []
    for idx, sample in enumerate(target_samples, start=1):
        p_local, route, escalated = _effective_local_confidence(sample, config=config)
        tier = "local" if not escalated else sample.expected_tier
        if tier == "local":
            route_kind = (
                "local_home_control"
                if route.task_type == "home_control"
                else "local_live_context"
            )
            tools: list[dict[str, object]] = []
            first_decision = "speak"
            first_audio = "spoken"
        else:
            route_kind = "fast" if tier == "fast" else tier
            tools = (
                [{"name": "GetLiveContext"}] if "temp" in sample.text.casefold() else []
            )
            first_decision = "escalate"
            first_audio = "none"
        records.append(
            {
                "schema_version": 1,
                "run_id": f"synth_{idx:04d}",
                "created_at": "2026-11-29T00:00:00+00:00",
                "stratum": sample.stratum,
                "user_text": sample.text,
                "final_speech_text": "",
                "route": {
                    "kind": route_kind,
                    "matched_capability": route.matched_capability,
                },
                "route_decision": {
                    "task_type": route.task_type,
                    "requires_llm": escalated,
                    "matched_capability": route.matched_capability,
                    "next_action": route.next_action,
                    "confidence": round(p_local, 4),
                },
                "first_response_decision": first_decision,
                "first_response_audio": first_audio,
                "tools": tools,
                "errors": [],
            }
        )
    return records


def _select_best_point(sweep: tuple[ThresholdSweepPoint, ...]) -> ThresholdSweepPoint:
    feasible = [pt for pt in sweep if pt.local_precision >= _MIN_ACCEPTABLE_PRECISION]
    pool = feasible or list(sweep)
    return min(
        pool,
        key=lambda pt: (
            pt.asymmetric_cost,
            -pt.local_precision,
            -pt.accuracy,
            abs(pt.threshold - DEFAULT_CALIBRATION_CONFIG.local_threshold),
        ),
    )


def run_calibration(
    samples: tuple[CalibrationSample, ...] | list[CalibrationSample] | None = None,
    *,
    real_traces_payload: object = None,
    config: CalibrationConfig = DEFAULT_CALIBRATION_CONFIG,
) -> CalibrationReport:
    """Calibrate threshold using synthetic corpus plus optional live HA traces."""
    synthetic = (
        tuple(samples) if samples is not None else build_synthetic_calibration_corpus()
    )
    merged: list[CalibrationSample] = list(synthetic)
    seen = {_NORMALIZE_TEXT_RE.sub("", item.text.casefold()) for item in synthetic}
    real_only_count = 0
    if real_traces_payload is not None:
        for item in samples_from_traces(real_traces_payload):
            key = _NORMALIZE_TEXT_RE.sub("", item.text.casefold())
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
            real_only_count += 1

    all_samples = tuple(merged)
    sweep = sweep_thresholds(all_samples, config=config)
    best = _select_best_point(sweep)
    current = evaluate_threshold(
        all_samples,
        threshold=config.local_threshold,
        config=config,
    )

    best_cfg = replace(config, local_threshold=best.threshold)
    probs: list[float] = []
    labels: list[int] = []
    per_stratum: dict[str, dict[str, object]] = {}
    misclassified: list[dict[str, object]] = []
    for sample in all_samples:
        p_local, route, escalated = _effective_local_confidence(sample, config=best_cfg)
        probs.append(p_local)
        labels.append(1 if sample.expected_local else 0)
        pred_local = not escalated
        if sample.stratum not in per_stratum:
            per_stratum[sample.stratum] = {"total": 0, "correct": 0, "local_pred": 0}
        bucket = per_stratum[sample.stratum]
        bucket["total"] = int(bucket["total"]) + 1
        if pred_local:
            bucket["local_pred"] = int(bucket["local_pred"]) + 1
        if pred_local == sample.expected_local:
            bucket["correct"] = int(bucket["correct"]) + 1
        else:
            misclassified.append(
                {
                    **sample.as_dict(),
                    "p_local": p_local,
                    "predicted_local": pred_local,
                    "decide_route_task_type": route.task_type,
                    "decide_route_requires_llm": route.requires_llm,
                }
            )

    platt_params = fit_platt_scaling(probs, labels)
    cv_ece, cv_brier = cross_validated_calibration(all_samples, config=best_cfg)
    ans_passed, ans_total = evaluate_answer_confidence_cases()
    return CalibrationReport(
        sample_count=len(all_samples),
        synthetic_count=len(synthetic),
        real_trace_count=real_only_count,
        recommended_threshold=best.threshold,
        best_point=best,
        current_point=current,
        sweep=sweep,
        per_stratum=per_stratum,
        misclassified=tuple(misclassified),
        answer_confidence_passed=ans_passed,
        answer_confidence_total=ans_total,
        aurc=compute_aurc(probs, labels),
        conformal_threshold=conformal_risk_threshold(probs, labels),
        cv_ece=cv_ece,
        cv_brier=cv_brier,
        platt_params=platt_params,
    )
