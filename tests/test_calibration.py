"""Tests for confidence-threshold calibration against synthetic + trace corpora."""

from __future__ import annotations

from custom_components.llm_gateway.calibration import (
    build_synthetic_calibration_corpus,
    build_synthetic_trace_records,
    run_calibration,
    samples_from_traces,
)
from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.confidence import assess_routing_confidence


def test_synthetic_calibration_corpus_covers_all_strata_and_languages() -> None:
    corpus = build_synthetic_calibration_corpus()
    strata = {sample.stratum for sample in corpus}
    assert len(corpus) >= 130
    assert {
        "simple_local_control",
        "simple_local_state",
        "polite_asr_noisy_local",
        "code_switching_bilingual",
        "indirect_pragmatic_speech",
        "negation_and_exceptive",
        "ellipsis_and_coreference",
        "multi_target_and_comparison",
        "reasoning_and_diagnostic",
        "deep_and_mid_reasoning",
        "planning_automation",
        "clock_meta_and_high_risk",
    }.issubset(strata)
    assert any(sample.text.isascii() for sample in corpus)
    assert any(not sample.text.isascii() for sample in corpus)


def test_calibration_sweep_meets_precision_recall_and_ece_targets() -> None:
    report = run_calibration()
    assert report.best_point.local_precision >= 0.96
    assert report.best_point.escalation_recall >= 0.95
    assert report.aurc <= 0.05
    assert report.cv_ece <= 0.12
    assert report.cv_brier <= 0.05
    assert 0.50 <= report.conformal_threshold <= 0.95
    assert report.answer_confidence_passed == report.answer_confidence_total
    coverages = [pt.local_coverage for pt in report.sweep]
    assert coverages == sorted(coverages, reverse=True)


def test_synthetic_trace_records_roundtrip() -> None:
    corpus = build_synthetic_calibration_corpus()
    records = build_synthetic_trace_records(corpus)
    assert len(records) == len(corpus)
    parsed = samples_from_traces({"data": {"records": records}})
    assert len(parsed) == len(corpus)
    assert all(
        raw.expected_local == rt.expected_local
        for raw, rt in zip(corpus, parsed, strict=True)
    )


def test_pragmatic_code_switching_and_exceptive_escalation() -> None:
    assert assess_routing_confidence("卧室有点闷").should_escalate_to_llm is True
    assert assess_routing_confidence("哪个房间最热？").should_escalate_to_llm is True
    assert (
        assess_routing_confidence(
            "除了厨房，其他房间的温度是多少？"
        ).should_escalate_to_llm
        is True
    )
    assert assess_routing_confidence("那卧室 2 呢？").should_escalate_to_llm is True
    assert assess_routing_confidence("把 bedroom 的 light 打开").distinct_areas == (
        "卧室",
    )
    assert decide_route("别关卧室灯").task_type == "ambiguous_entity_query"


def test_samples_from_traces_parses_storage_and_list_with_dedup() -> None:
    records = [
        {
            "user_text": "卧室的温控现在开着吗？",
            "route": {"kind": "local_live_context"},
        },
        {"user_text": "卧室的温控现在开着吗", "route": {"kind": "local_live_context"}},
        {
            "user_text": "如果我要做自动化，怎么设置卧室空调静音？",
            "route": {"kind": "deep"},
        },
        {"user_text": "", "route": {"kind": "fast"}},
    ]
    from_storage = samples_from_traces({"data": {"records": records}})
    from_list = samples_from_traces(records)
    assert len(from_storage) == 2
    assert from_list == from_storage
    assert from_storage[0].expected_tier == "local"
    assert from_storage[1].expected_tier == "deep"


def test_real_trace_regressions_route_correctly() -> None:
    auto_route = decide_route("如果我要做自动化，怎么设置卧室空调静音？")
    assert auto_route.route == "deep"
    assert auto_route.task_type == "planning"
    assert auto_route.next_action == "plan_async"

    polite_route = decide_route("麻烦帮我看一下卧室自动温控现在开着吗呀")
    assert polite_route.route == "local_live_context"
    assert polite_route.task_type == "device_state_query"
    assert polite_route.requires_llm is False
