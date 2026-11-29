"""Tests for pre-execution routing confidence and local-to-LLM escalation."""

from __future__ import annotations

from custom_components.llm_gateway.capabilities import RouteDecision, decide_route
from custom_components.llm_gateway.confidence import (
    LOCAL_ROUTING_CONFIDENCE_THRESHOLD,
    assess_routing_confidence,
    evaluate_local_answer_confidence,
    extract_distinct_areas,
    is_clock_time_query,
)
from custom_components.llm_gateway.turn_loops import TurnLoopResult


def test_extract_distinct_areas_preserves_numbered_rooms() -> None:
    assert extract_distinct_areas("卧室 2 温控开着吗？") == ("卧室 2",)
    assert extract_distinct_areas("对比卧室和卧室 2 现在的温度和开关状态") == (
        "卧室",
        "卧室 2",
    )


def test_is_clock_time_query_handles_clock_without_home_sensors() -> None:
    assert is_clock_time_query("现在几点了？") is True
    assert is_clock_time_query("今天星期几？") is True
    assert is_clock_time_query("What time is it?") is True
    assert is_clock_time_query("卧室现在多少度") is False


def test_assess_routing_confidence_and_complex_escalations() -> None:
    cmp_conf = assess_routing_confidence(
        "请用一句话对比卧室和卧室 2 现在的温度和开关状态。"
    )
    assert cmp_conf.should_escalate_to_llm is True
    assert cmp_conf.score < LOCAL_ROUTING_CONFIDENCE_THRESHOLD
    assert cmp_conf.distinct_areas == ("卧室", "卧室 2")

    cmp_route = decide_route("请用一句话对比卧室和卧室 2 现在的温度和开关状态。")
    assert cmp_route.requires_llm is True
    assert cmp_route.route == "fast"
    assert cmp_route.requires_live_home_context is True
    assert cmp_route.allowed_tools == ("GetLiveContext",)
    assert cmp_route.metadata["confidence_breakdown"]["escalation_reason"]

    why_route = decide_route("为什么卧室空调没开？")
    assert why_route.requires_llm is True
    assert why_route.route == "fast"
    assert why_route.requires_live_home_context is True
    assert why_route.task_type != "domain_inventory_query"

    colder_route = decide_route("卧室和卧室 2 哪个更冷？")
    assert colder_route.requires_llm is True
    assert colder_route.route == "fast"
    assert colder_route.requires_live_home_context is True

    mid_route = decide_route("分析一下为什么卧室空调反复启停")
    assert mid_route.requires_llm is True
    assert mid_route.route == "mid"

    clock_route = decide_route("现在几点了？")
    assert clock_route.requires_llm is True
    assert clock_route.route == "fast"
    assert clock_route.task_type == "general_conversation"


def test_simple_local_queries_keep_high_confidence_and_stay_local() -> None:
    for utterance in (
        "卧室的温控现在开着吗？",
        "卧室 2 温控开着吗？",
        "家里一共有几个房间？",
        "卧室温度是多少？",
        "家里的温度是什么样的？",
    ):
        conf = assess_routing_confidence(utterance)
        assert conf.should_escalate_to_llm is False, utterance
        assert conf.score >= LOCAL_ROUTING_CONFIDENCE_THRESHOLD, utterance
        route = decide_route(utterance)
        assert route.requires_llm is False, utterance


def test_evaluate_local_answer_confidence_preserves_sensor_refusal() -> None:
    generic_home_route = RouteDecision(
        task_family="home_state",
        task_type="home_state",
        confidence=0.74,
        requires_live_home_context=True,
        allowed_tools=("GetLiveContext",),
        next_action="call_tool_then_local_render",
        route="local_live_context",
    )
    failed_generic = TurnLoopResult(
        status="failed",
        speech="暂时没有本地状态数据。",
        route_kind="local_live_context",
        route_model="live_context_renderer",
        stop_reason="no_renderable_state",
        outcome_verdict={"answerable": False, "target_covered": False},
    )
    generic_verdict = evaluate_local_answer_confidence(
        generic_home_route,
        failed_generic,
    )
    assert generic_verdict.should_escalate_to_llm is True
    assert generic_verdict.score == 0.0

    explicit_sensor_route = RouteDecision(
        task_family="home_state",
        task_type="indoor_environment_query",
        confidence=0.82,
        requires_live_home_context=True,
        allowed_tools=("GetLiveContext",),
        next_action="call_tool_then_local_render",
        route="local_live_context",
    )
    sensor_verdict = evaluate_local_answer_confidence(
        explicit_sensor_route,
        failed_generic,
    )
    assert sensor_verdict.should_escalate_to_llm is False

    ok_result = TurnLoopResult(
        status="complete",
        speech="卧室自动温控现在开着。",
        route_kind="local_live_context",
        route_model="live_context_renderer",
        stop_reason="answered",
        outcome_verdict={"answerable": True, "target_covered": True},
    )
    ok_verdict = evaluate_local_answer_confidence(generic_home_route, ok_result)
    assert ok_verdict.should_escalate_to_llm is False
    assert ok_verdict.score == 1.0
