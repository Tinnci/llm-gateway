"""Tests for compressed diagnostic traces."""

from __future__ import annotations

from datetime import UTC, datetime

import custom_components.llm_gateway.traces as traces_module
from custom_components.llm_gateway.const import (
    CONF_DIAGNOSTIC_TRACES,
    CONF_TRACE_INCLUDE_RAW_MESSAGES,
    CONF_TRACE_MAX_RUNS,
    CONF_TRACE_RETENTION_HOURS,
)
from custom_components.llm_gateway.observability import run_summary
from custom_components.llm_gateway.traces import TraceStore, TraceTurn
from custom_components.llm_gateway.voice_runs import VoiceRunRecorder


async def test_trace_store_is_disabled_by_default(hass):
    store = TraceStore(hass, "entry-disabled")
    await store.async_load()

    await store.async_record_turn(
        {},
        TraceTurn(
            conversation_id="conv-1",
            user_text="打开客厅灯",
            assistant_text="好了。",
            route={"kind": "fast", "model": "m"},
            latency_ms=42,
            status="ok",
            raw_payload={"messages": []},
        ),
    )

    assert store.snapshot()["records"] == []


async def test_trace_store_records_bounded_summary_without_raw(hass):
    store = TraceStore(hass, "entry-summary")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 2,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-1",
            user_text="查一下卧室温度",
            assistant_text="卧室现在 24 度。",
            route={"kind": "fast", "model": "fast-model", "max_tokens": 512},
            latency_ms=88,
            status="ok",
            timeline=[{"stage": "received", "t_ms": 0, "status": "ok", "attrs": {}}],
            raw_payload={
                "grounding": {
                    "status": "repaired",
                    "candidates": ["诗经", "关雎"],
                    "repairs": [{"from": "诗经·关关", "to": "诗经·关雎"}],
                },
                "messages": [{"role": "user", "content": "查一下卧室温度"}],
            },
        ),
    )

    snapshot = store.snapshot()
    record = snapshot["records"][0]
    assert record["conversation_id"] == "conv-1"
    assert record["user_text"] == "查一下卧室温度"
    assert record["assistant_text"] == "卧室现在 24 度。"
    assert record["route"]["kind"] == "fast"
    assert record["timeline"][0]["stage"] == "received"
    assert record["grounding"]["status"] == "repaired"
    assert record["grounding"]["repairs"] == [{"from": "诗经·关关", "to": "诗经·关雎"}]
    assert "raw_payload" not in record
    assert snapshot["storage"]["records"] == 1
    assert snapshot["storage"]["compressed_bytes"] == 0


async def test_room_policy_evidence_keeps_scalar_types_through_recording(hass):
    recorder = VoiceRunRecorder()
    run_id = recorder.start(conversation_id="comfort", user_text="卧室")
    observation = {
        "matches_request": True,
        "override_suppressed": False,
        "override_temperature": 25.5,
        "override_until": None,
    }
    recorder.mark(
        run_id,
        "local_capability_execute",
        attrs={
            "service_calls": [
                {
                    "control_scope": "room_comfort",
                    "dispatch_status": "sent",
                    "confirmation_status": "unknown",
                    "policy_observation": observation,
                }
            ]
        },
    )
    observation["matches_request"] = False
    store = TraceStore(hass, "entry-policy-evidence")
    await store.async_record_turn(
        {CONF_DIAGNOSTIC_TRACES: True},
        TraceTurn(
            conversation_id="comfort",
            user_text="卧室",
            assistant_text="卧室舒适目标已保存为25.5度。",
            route={"kind": "local_action", "terminal_outcome": "executed"},
            latency_ms=120,
            status="complete",
            raw_payload={},
            timeline=recorder.finish(run_id, status="complete"),
        ),
    )
    reloaded = TraceStore(hass, "entry-policy-evidence")
    await reloaded.async_load()
    summary = run_summary(reloaded.snapshot()["records"][0])
    [dispatch] = summary["interaction"]["dispatches"]
    saved = dispatch["policy_observation"]
    assert saved["matches_request"] is True
    assert saved["override_suppressed"] is False
    assert saved["override_temperature"] == 25.5
    assert saved["override_until"] is None
    assert dispatch["confirmation_status"] == "unknown"


async def test_trace_store_attaches_satellite_diagnostic_snapshot(hass):
    hass.states.async_set(
        "sensor.kukui_diagnostic_snapshot",
        "warning",
        {
            "snapshot": {
                "schema_version": 1,
                "generated_at": "2026-06-21T08:00:00+00:00",
                "dependency_edges": [
                    {"from": "pipewire.graph", "to": "systemd_user.wyoming_satellite"}
                ],
                "startup_order": [
                    {
                        "id": "pipewire.graph",
                        "requires": ["kernel.audio_devices"],
                    }
                ],
                "state_roots": {"runtime": "/run/user/1000"},
                "pipewire_graph": {
                    "aec_enabled": True,
                    "aec_reference_active": False,
                },
                "asr": {"metrics": {"phase": "complete"}},
                "tts": {
                    "last_synthesis_trace": {
                        "status": "success",
                        "message_chars": 8,
                    }
                },
                "acoustic_measurement": {
                    "echo_suppression_db": 14.2,
                    "false_vad_during_tts": False,
                },
                "checks": [
                    {
                        "id": "pipewire.nodes.visible",
                        "status": "warning",
                        "layer": "pipewire",
                        "evidence": [{"kukui_aec_source_visible": False}],
                        "repair_hint": "Inspect pactl list sources.",
                    },
                    {
                        "id": "voice.entities.available",
                        "status": "error",
                        "layer": "homeassistant",
                        "depends_on": ["pipewire.nodes.visible"],
                        "evidence": ["conversation.llm_gateway"],
                        "repair_hint": "Check HA entities.",
                    },
                ],
            },
        },
    )
    store = TraceStore(hass, "entry-diagnostic-snapshot")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 2,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-diagnostic",
            user_text="打开客厅灯",
            assistant_text="好了。",
            route={"kind": "fast", "model": "fast-model"},
            latency_ms=90,
            status="complete",
            raw_payload={"messages": []},
        ),
    )

    diagnostic = store.snapshot()["records"][0]["diagnostic_snapshot"]
    assert diagnostic["available"] is True
    assert diagnostic["schema_version"] == 1
    assert diagnostic["status"] == "error"
    assert diagnostic["check_counts"] == {
        "ok": 0,
        "warning": 1,
        "error": 1,
        "blocked": 0,
    }
    assert diagnostic["first_failing_check"]["id"] == "pipewire.nodes.visible"
    assert (
        "voice.entities.available"
        in diagnostic["first_failing_check"]["blocking_dependents"]
    )
    assert diagnostic["checks"][0]["evidence"] == [{"kukui_aec_source_visible": False}]
    assert diagnostic["pipewire_graph"]["aec_enabled"] is True
    assert diagnostic["tts"]["last_synthesis_trace"]["message_chars"] == 8
    assert diagnostic["acoustic_measurement"]["echo_suppression_db"] == 14.2


async def test_trace_store_projects_endpoint_and_interrupt_evidence(hass):
    observed_at = datetime.now(UTC).isoformat()
    hass.states.async_set(
        "sensor.kukui_diagnostic_snapshot",
        "ok",
        {
            "schema_version": 1,
            "generated_at": observed_at,
            "non_ok_checks": [],
            "asr_endpoint": {
                "endpoint_detected": True,
                "source": "doubao-asr",
                "request_id": "asr-1",
                "observed_at": observed_at,
                "endpoint_latency_ms": 930,
            },
            "playback_interrupt": {
                "phase": "interrupted",
                "source": "kukui-display-agent",
                "request_id": "interrupt-1",
                "triggered_at": observed_at,
                "barge_in_stop_latency_ms": 42,
            },
        },
    )
    recorder = VoiceRunRecorder()
    turn_id = recorder.start(conversation_id="conv-1", user_text="停")
    recorder.mark(turn_id, "turn_started")
    recorder.mark(turn_id, "barge_in_requested", attrs={"request_id": "interrupt-1"})
    timeline = recorder.finish(turn_id, status="complete")
    store = TraceStore(hass, "entry-event-stream")
    await store.async_load()

    await store.async_record_turn(
        {CONF_DIAGNOSTIC_TRACES: True},
        TraceTurn(
            conversation_id="conv-1",
            user_text="停",
            assistant_text="已停止。",
            route={"kind": "local_control"},
            latency_ms=50,
            status="complete",
            run_id=turn_id,
            timeline=timeline,
            raw_payload={"messages": []},
        ),
    )

    events = store.snapshot()["records"][0]["event_stream"]
    endpoint, received = events[:2]
    requested = next(
        event
        for event in events
        if event["event_type"] == "playback.interrupt.requested"
    )
    observed = events[-1]
    assert endpoint["event_type"] == "asr.endpoint.detected"
    assert endpoint["correlation"] == "snapshot_time_window"
    assert received["caused_by"] == endpoint["event_id"]
    assert observed["event_type"] == "playback.interrupt.observed"
    assert observed["caused_by"] == requested["event_id"]
    assert observed["payload"]["barge_in_stop_latency_ms"] == 42
    chain = store.snapshot()["records"][0]["causal_chain"]
    assert chain == {
        "applicable": True,
        "complete": True,
        "ordered": True,
        "required_event_types": [
            "asr.endpoint.detected",
            "gateway.turn.started",
            "playback.interrupt.requested",
            "playback.interrupt.observed",
        ],
        "missing_event_types": [],
        "barge_in_stop_latency_ms": 42,
        "evidence_mode": "producer_request_id",
    }


async def test_trace_store_rejects_unmatched_playback_interrupt_evidence(hass):
    observed_at = datetime.now(UTC).isoformat()
    hass.states.async_set(
        "sensor.kukui_diagnostic_snapshot",
        "ok",
        {
            "generated_at": observed_at,
            "non_ok_checks": [],
            "playback_interrupt": {
                "phase": "interrupted",
                "request_id": "another-turn",
                "triggered_at": observed_at,
                "barge_in_stop_latency_ms": 12,
            },
        },
    )
    recorder = VoiceRunRecorder()
    turn_id = recorder.start(conversation_id="conv-2", user_text="停")
    recorder.mark(turn_id, "turn_started")
    recorder.mark(turn_id, "barge_in_requested", attrs={"request_id": turn_id})
    store = TraceStore(hass, "entry-unmatched-interrupt")
    await store.async_load()

    await store.async_record_turn(
        {CONF_DIAGNOSTIC_TRACES: True},
        TraceTurn(
            conversation_id="conv-2",
            user_text="停",
            assistant_text="已停止。",
            route={"kind": "local_control"},
            latency_ms=20,
            status="complete",
            raw_payload={},
            run_id=turn_id,
            timeline=recorder.finish(turn_id, status="complete"),
        ),
    )

    record = store.snapshot()["records"][0]
    assert "playback.interrupt.observed" not in {
        event["event_type"] for event in record["event_stream"]
    }
    assert record["causal_chain"]["complete"] is False


async def test_trace_store_keeps_blocked_diagnostics_distinct(hass):
    hass.states.async_set(
        "sensor.kukui_diagnostic_snapshot",
        "ok",
        {
            "snapshot": {
                "schema_version": 1,
                "checks": [
                    {
                        "id": "acoustic.measurement.available",
                        "status": "warning",
                        "layer": "acoustic",
                    },
                    {
                        "id": "acoustic.barge_in.measured",
                        "status": "blocked",
                        "layer": "acoustic",
                        "depends_on": ["acoustic.measurement.available"],
                    },
                ],
            },
        },
    )
    store = TraceStore(hass, "entry-diagnostic-blocked")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 2,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-diagnostic-blocked",
            user_text="测试",
            assistant_text="好了。",
            route={"kind": "fast"},
            latency_ms=10,
            status="complete",
            raw_payload={},
        ),
    )

    diagnostic = store.snapshot()["records"][0]["diagnostic_snapshot"]
    assert diagnostic["status"] == "warning"
    assert diagnostic["check_counts"] == {
        "ok": 0,
        "warning": 1,
        "error": 0,
        "blocked": 1,
    }
    assert diagnostic["first_failing_check"]["id"] == "acoustic.measurement.available"


async def test_trace_store_preserves_compact_projection_total_counts(hass):
    hass.states.async_set(
        "sensor.kukui_diagnostic_snapshot",
        "warning",
        {
            "schema_version": 1,
            "generated_at": "2026-07-17T12:26:49+00:00",
            "check_count": 30,
            "status_counts": {"ok": 25, "warning": 1, "blocked": 4},
            "non_ok_count": 5,
            "non_ok_checks": [
                {
                    "id": "tts.synthesis_trace.available",
                    "status": "blocked",
                    "layer": "tts",
                },
                {
                    "id": "acoustic.measurement.available",
                    "status": "warning",
                    "layer": "acoustic",
                },
                {
                    "id": "acoustic.false_vad.absent",
                    "status": "blocked",
                    "layer": "acoustic",
                    "depends_on": ["acoustic.measurement.available"],
                },
                {
                    "id": "acoustic.echo_suppression.measured",
                    "status": "blocked",
                    "layer": "acoustic",
                    "depends_on": ["acoustic.measurement.available"],
                },
                {
                    "id": "acoustic.barge_in.measured",
                    "status": "blocked",
                    "layer": "acoustic",
                    "depends_on": ["acoustic.measurement.available"],
                },
            ],
            "full_snapshot_endpoint": "http://127.0.0.1:10710/diagnostic-snapshot",
        },
    )
    store = TraceStore(hass, "entry-diagnostic-compact")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 2,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-diagnostic-compact",
            user_text="测试",
            assistant_text="好了。",
            route={"kind": "fast"},
            latency_ms=10,
            status="complete",
            raw_payload={},
        ),
    )

    diagnostic = store.snapshot()["records"][0]["diagnostic_snapshot"]
    assert diagnostic["status"] == "warning"
    assert diagnostic["projection"] == "recorder_safe_compact"
    assert diagnostic["complete"] is False
    assert diagnostic["check_count"] == 30
    assert diagnostic["non_ok_count"] == 5
    assert diagnostic["check_counts"] == {
        "ok": 25,
        "warning": 1,
        "error": 0,
        "blocked": 4,
    }
    assert len(diagnostic["checks"]) == 5


async def test_trace_timeline_spans_keep_structured_inventory_attrs(hass):
    store = TraceStore(hass, "entry-inventory")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 2,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-inventory",
            user_text="你能看到哪些设备？",
            assistant_text="我能看到已暴露给助手的设备。",
            route={
                "kind": "local_static_context",
                "model": "device_inventory_renderer",
            },
            latency_ms=35,
            status="complete",
            timeline=[
                {
                    "stage": "local_inventory_render",
                    "t_ms": 10,
                    "status": "ok",
                    "attrs": {
                        "task_type": "device_inventory_query",
                        "llm_used": False,
                        "tools_used": [],
                        "entities": [
                            {
                                "name": "客厅灯",
                                "domain": "light",
                                "areas": ["客厅"],
                            }
                        ],
                    },
                }
            ],
            raw_payload={"messages": []},
        ),
    )

    attrs = store.snapshot()["records"][0]["timeline_spans"][0]["attrs"]
    assert attrs["tools_used"] == []
    assert attrs["entities"][0]["name"] == "客厅灯"
    assert attrs["entities"][0]["areas"] == ["客厅"]


async def test_trace_store_compresses_and_redacts_raw_payload(hass):
    store = TraceStore(hass, "entry-raw")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_INCLUDE_RAW_MESSAGES: True,
            CONF_TRACE_MAX_RUNS: 3,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-raw",
            user_text="打开前门",
            assistant_text="要打开前门门锁吗？请确认。",
            route={"kind": "fast", "model": "fast-model"},
            latency_ms=120,
            status="ok",
            raw_payload={
                "api_key": "should-not-be-stored",
                "headers": {"authorization": "Bearer secret"},
                "messages": [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "function": {
                                    "name": "HassTurnOn",
                                    "arguments": '{"domain":"lock"}',
                                },
                            },
                        ],
                    },
                    {
                        "role": "tool",
                        "name": "HassTurnOn",
                        "tool_call_id": "call-1",
                        "content": '{"error":"confirmation required"}',
                    },
                ],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert record["raw_payload_meta"]["encoding"] == "json+zlib+base64"
    assert record["raw_payload_meta"]["compressed_bytes"] > 0
    assert record["raw_payload"]["api_key"] == "[redacted]"
    assert record["raw_payload"]["headers"]["authorization"] == "[redacted]"
    assert record["tools"][0]["name"] == "HassTurnOn"
    assert record["tools"][0]["phase"] == "call"
    assert record["tools"][0]["args"] == {"domain": "lock"}
    assert record["tools"][1]["phase"] == "result"
    assert record["tools"][1]["tool_call_id"] == "call-1"
    assert record["actions"][0]["risk"] == "high"
    assert record["debug_flags"]["high_risk"]


async def test_trace_store_prunes_to_configured_run_limit(hass):
    store = TraceStore(hass, "entry-prune")
    await store.async_load()
    options = {
        CONF_DIAGNOSTIC_TRACES: True,
        CONF_TRACE_MAX_RUNS: 2,
        CONF_TRACE_RETENTION_HOURS: 24,
    }

    for index in range(3):
        await store.async_record_turn(
            options,
            TraceTurn(
                conversation_id=f"conv-{index}",
                user_text=f"user {index}",
                assistant_text=f"assistant {index}",
                route={"kind": "fast", "model": "m"},
                latency_ms=10,
                status="ok",
                raw_payload={"messages": []},
            ),
        )

    records = store.snapshot()["records"]
    assert [record["conversation_id"] for record in records] == ["conv-2", "conv-1"]


async def test_trace_store_serializes_debug_run_detail(hass):
    store = TraceStore(hass, "entry-debug-detail")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-search",
            user_text="查一下这个错误码",
            assistant_text="我没查到可靠结果。",
            route={
                "kind": "mid",
                "model": "mid-model",
                "provider_attempts": [
                    {
                        "provider": "primary",
                        "model": "mid-model",
                        "status": "complete",
                        "latency_ms": 1200,
                    }
                ],
            },
            latency_ms=1800,
            status="complete",
            timeline=[
                {
                    "stage": "received",
                    "t_ms": 0,
                    "status": "ok",
                    "attrs": {},
                },
                {
                    "stage": "first_response",
                    "t_ms": 40,
                    "status": "ok",
                    "attrs": {
                        "task_type": "search_needed",
                        "cue": "search",
                        "spoken_hint": "我查一下。",
                    },
                },
                {
                    "stage": "first_response_audio",
                    "t_ms": 42,
                    "status": "error",
                    "attrs": {
                        "first_response_audio.scheduled": True,
                        "first_response_audio.suppressed_reason": (
                            "playback_unavailable"
                        ),
                    },
                },
                {
                    "stage": "search_result",
                    "t_ms": 1400,
                    "status": "error",
                    "attrs": {"name": "search_web", "error": "TimeoutError"},
                },
                {
                    "stage": "complete",
                    "t_ms": 1800,
                    "status": "complete",
                    "attrs": {},
                },
            ],
            raw_payload={
                "input": {
                    "text": "查一下这个错误码",
                    "conversation_id": "conv-search",
                    "language": "zh-CN",
                },
                "speech": {"final": "我没查到可靠结果。", "tts_cleaned": True},
                "tool_events": [
                    {
                        "phase": "call",
                        "tool_call_id": "search-1",
                        "name": "search_web",
                        "external": True,
                        "args": {"query": "E7 错误码"},
                    },
                    {
                        "phase": "result",
                        "tool_call_id": "search-1",
                        "name": "search_web",
                        "status": "error",
                        "error": "TimeoutError",
                        "result": {"error": "TimeoutError"},
                    },
                ],
                "grounding": {
                    "status": "verifier_error",
                    "reason": "verifier_returned_non_json",
                    "evidence": [
                        {
                            "evidence_id": "ev-1",
                            "source_id": "https://example.test",
                            "evidence_type": "quote_origin",
                            "text": "typed evidence",
                            "included_in_final": False,
                        }
                    ],
                    "verifier": {"mode": "model", "raw_excerpt": "not json"},
                },
                "earcon_events": [
                    {
                        "turn_id": "conv-search",
                        "earcon_name": "search",
                        "semantic_state": "searching",
                        "scheduled_at_ms": 40,
                        "played_at_ms": 40,
                        "duration_ms": 194,
                        "priority": 50,
                        "can_play_while_listening": False,
                        "quiet_hours_behavior": "attenuate",
                        "trace_event_name": "earcon_search",
                        "suppressed_reason": "",
                        "volume_profile": "normal",
                        "microphone_hot": False,
                        "quiet_hours_applied": False,
                    }
                ],
                "display_status_events": [
                    {
                        "id": "display-1",
                        "turn_id": "conv-search",
                        "state": "searching",
                        "title": "Searching",
                        "short_text": "我查一下。",
                        "privacy_level": "private",
                        "progress": "indeterminate",
                        "action_buttons": ["cancel", "open_panel"],
                        "expires_at": "2026-06-19T00:00:45+00:00",
                        "source": "voice_gateway",
                        "deep_link": "/voice-harness/runs/conv-search",
                        "created_at": "2026-06-19T00:00:00+00:00",
                    }
                ],
                "first_response_audio_events": [
                    {
                        "id": "audio-1",
                        "turn_id": "conv-search",
                        "text": "我查一下。",
                        "phrase_key": "search",
                        "scheduled": True,
                        "scheduled_at_ms": 40,
                        "played": False,
                        "played_at_ms": None,
                        "source": "cached_tts",
                        "backend": "none",
                        "suppressed_reason": "playback_unavailable",
                        "target_ms": 300,
                    }
                ],
                "messages": [],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert record["input"]["conversation_id"] == "conv-search"
    assert record["first_response_decision"]["cue"] == "search"
    assert record["first_response_decision"]["triggered_ms"] == 40
    assert record["debug_flags"]["search"]
    assert record["debug_flags"]["deep_verifier_waited"]
    assert record["verifier_mode"] == "blocking"
    assert record["search_debug"]["queries"] == ["E7 错误码"]
    assert record["search_debug"]["providers"] == [
        {"provider": "", "status": "error", "error": "TimeoutError"}
    ]
    assert record["tools"][0]["name"] == "search_web"
    assert record["grounding"]["evidence"][0]["evidence_type"] == "quote_origin"
    assert record["earcons"][0]["earcon_name"] == "search"
    assert record["display_status"]["latest"]["state"] == "searching"
    assert record["display_status"]["latest"]["action_buttons"] == [
        "cancel",
        "open_panel",
    ]
    assert record["first_response_audio"]["scheduled"] is True
    assert record["first_response_audio"]["played"] is False
    assert record["first_response_audio"]["suppressed_reason"] == "playback_unavailable"
    audio_path = next(
        item
        for item in record["critical_path"]
        if item["stage"] == "first_response_audio"
    )
    assert audio_path["blocking"] is False
    assert audio_path["reason"] == "feedback_playback"
    assert record["errors"][0]["type"] == "tool_error"
    assert record["timeline_spans"][1]["stage"] == "first_response"


async def test_trace_store_summarizes_weather_tool_loop_debug_fields(hass):
    store = TraceStore(hass, "entry-weather-debug")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-weather",
            user_text="今天天气。",
            assistant_text="暂时没有本地天气数据。",
            route={"kind": "fast", "model": "fast-model"},
            latency_ms=1400,
            status="complete",
            timeline=[
                {"stage": "received", "t_ms": 0, "status": "ok", "attrs": {}},
                {
                    "stage": "first_response",
                    "t_ms": 50,
                    "status": "ok",
                    "attrs": {
                        "task_type": "weather_query",
                        "cue": "none",
                        "spoken_hint": "",
                        "reason": "home_state_weather",
                    },
                },
                {
                    "stage": "tool_call",
                    "t_ms": 500,
                    "status": "ok",
                    "attrs": {
                        "iteration": 1,
                        "names": ["GetLiveContext"],
                    },
                },
                {
                    "stage": "tool_result",
                    "t_ms": 650,
                    "status": "ok",
                    "attrs": {
                        "iteration": 1,
                        "name": "GetLiveContext",
                    },
                },
                {
                    "stage": "tool_call_suppressed",
                    "t_ms": 1100,
                    "status": "error",
                    "attrs": {
                        "iteration": 2,
                        "name": "GetLiveContext",
                        "reason": "duplicate_live_context",
                    },
                },
                {
                    "stage": "forced_final",
                    "t_ms": 1101,
                    "status": "ok",
                    "attrs": {
                        "iteration": 2,
                        "reason": "duplicate_live_context",
                    },
                },
                {
                    "stage": "complete",
                    "t_ms": 1400,
                    "status": "complete",
                    "attrs": {},
                },
            ],
            raw_payload={
                "input": {"text": "今天天气。", "conversation_id": "conv-weather"},
                "speech": {"final": "暂时没有本地天气数据。"},
                "tool_events": [
                    {
                        "phase": "call",
                        "tool_call_id": "live-1",
                        "name": "GetLiveContext",
                        "args": {},
                    },
                    {
                        "phase": "result",
                        "tool_call_id": "live-1",
                        "name": "GetLiveContext",
                        "status": "ok",
                        "result": {"success": True, "result": {}},
                    },
                ],
                "grounding": {"status": "not_required", "verifier": {}},
                "messages": [],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert record["first_response_decision"]["task_type"] == "weather_query"
    assert record["search_gate"]["decision"] == "local_weather_first"
    assert record["search_gate"]["reason"] == "home_state_weather"
    assert record["search_debug"]["searched"] is False
    assert record["weather_context_path"]["path"] == "GetLiveContext"
    assert record["weather_context_path"]["get_live_context_calls"] == 1
    assert record["weather_context_path"]["duplicate_live_context_suppressed"] is True
    assert record["tool_calls_by_iteration"][0]["calls"] == ["GetLiveContext"]
    assert record["tool_calls_by_iteration"][1]["suppressions"][0]["reason"] == (
        "duplicate_live_context"
    )
    assert record["duplicate_tool_suppressions"][0]["name"] == "GetLiveContext"
    assert record["completion"]["complete"] is True
    assert record["completion"]["last_active_stage"] == "complete"


async def test_trace_store_ignores_live_context_residue_for_non_weather_tasks(hass):
    store = TraceStore(hass, "entry-non-weather-live-context-residue")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-literature",
            user_text="Can you tell me more about what Virginia Wolf have written?",
            assistant_text="Virginia Woolf wrote Mrs Dalloway.",
            route={"kind": "fast", "model": "fast"},
            latency_ms=700,
            status="complete",
            timeline=[
                {
                    "stage": "first_response",
                    "t_ms": 10,
                    "status": "ok",
                    "attrs": {
                        "task_type": "works_by_author_query",
                        "cue": "none",
                        "spoken_hint": "",
                        "reason": "stable_knowledge",
                    },
                },
                {"stage": "complete", "t_ms": 700, "status": "complete", "attrs": {}},
            ],
            raw_payload={
                "input": {
                    "text": (
                        "Can you tell me more about what Virginia Wolf have written?"
                    )
                },
                "speech": {"final": "Virginia Woolf wrote Mrs Dalloway."},
                "tool_events": [
                    {
                        "phase": "call",
                        "tool_call_id": "stale-live-1",
                        "name": "GetLiveContext",
                        "args": {},
                    }
                ],
                "grounding": {"status": "not_required", "verifier": {}},
                "messages": [],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert record["weather_context_path"]["active"] is False
    assert record["weather_context_path"]["path"] == "not_weather"
    assert record["weather_context_path"]["ignored_get_live_context_calls"] == 1


async def test_trace_store_marks_captured_earcon_degraded_without_aec_reference(hass):
    store = TraceStore(hass, "entry-audio-graph")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-earcon",
            user_text="卧室温度是多少？",
            assistant_text="卧室现在 24 度。",
            route={"kind": "local_live_context", "model": "live_context_renderer"},
            latency_ms=180,
            status="complete",
            timeline=[
                {"stage": "received", "t_ms": 0, "status": "ok", "attrs": {}},
                {
                    "stage": "feedback",
                    "t_ms": 5,
                    "status": "ok",
                    "attrs": {
                        "earcon_name": "captured",
                        "audio_playback_joined_critical_path": False,
                    },
                },
                {
                    "stage": "local_live_context_call",
                    "t_ms": 20,
                    "status": "ok",
                    "attrs": {"name": "GetLiveContext"},
                },
                {"stage": "complete", "t_ms": 180, "status": "complete", "attrs": {}},
            ],
            raw_payload={
                "earcon_events": [
                    {
                        "turn_id": "conv-earcon",
                        "earcon_name": "captured",
                        "semantic_state": "captured",
                        "scheduled_at_ms": 5,
                        "played_at_ms": 5,
                        "duration_ms": 148,
                        "priority": 40,
                        "can_play_while_listening": True,
                        "quiet_hours_behavior": "suppress_noncritical",
                        "trace_event_name": "earcon_captured",
                        "suppressed_reason": "",
                        "volume_profile": "normal",
                        "microphone_hot": False,
                        "quiet_hours_applied": False,
                    }
                ],
                "messages": [],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert record["audio_graph"]["aec_enabled"] is False
    assert record["audio_graph"]["aec_reference_active"] is False
    assert record["audio_graph"]["earcon_in_aec_reference"] is False
    assert record["earcon_diagnostics"]["earcon_name"] == "captured"
    assert record["earcon_diagnostics"]["can_play_while_listening"] is True
    assert record["earcon_diagnostics"]["full_duplex_mode"] == "degraded"
    assert record["earcon_diagnostics"]["ignore_window_ms"] == 148
    assert record["critical_path_flags"] == {
        "feedback_blocking_critical_path": False,
        "audio_playback_joined_critical_path": False,
    }


async def test_trace_store_uses_provided_full_duplex_audio_diagnostics(hass):
    store = TraceStore(hass, "entry-audio-graph-provided")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-aec",
            user_text="停",
            assistant_text="已停止。",
            route={"kind": "local_control", "model": "voice_runtime_control"},
            latency_ms=90,
            status="complete",
            timeline=[
                {
                    "stage": "earcon_diagnostics",
                    "t_ms": 10,
                    "status": "ok",
                    "attrs": {
                        "earcon_name": "captured",
                        "can_play_while_listening": True,
                        "mic_open_during_earcon": True,
                        "vad_threshold_profile": "normal",
                        "ignore_window_ms": 0,
                        "false_vad_during_earcon": False,
                        "asr_partial_during_earcon": "",
                        "full_duplex_mode": "full",
                    },
                }
            ],
            raw_payload={
                "audio_graph": {
                    "raw_mic_source": "alsa:hw:0",
                    "aec_mic_source": "pipewire:echo-cancel",
                    "vad_source": "pipewire:echo-cancel",
                    "endpoint_source": "pipewire:echo-cancel",
                    "asr_source": "pipewire:echo-cancel",
                    "wake_word_source": "pipewire:echo-cancel",
                    "playback_sink": "pipewire:voice-playback",
                    "render_reference_source": "pipewire:voice-playback.monitor",
                    "aec_enabled": True,
                    "aec_reference_active": True,
                    "earcon_in_aec_reference": True,
                    "tts_in_aec_reference": True,
                    "container_bypasses_host_audio_processing": False,
                },
                "aec_diagnostics": {
                    "raw_echo_rms": 120.0,
                    "aec_echo_rms": 12.0,
                    "echo_suppression_db": 20.0,
                    "double_talk_detected": False,
                    "residual_echo_likelihood": "low",
                },
                "messages": [],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert record["audio_graph"]["aec_enabled"] is True
    assert record["audio_graph"]["earcon_in_aec_reference"] is True
    assert record["earcon_diagnostics"]["full_duplex_mode"] == "full"
    assert record["aec_diagnostics"]["echo_suppression_db"] == 20.0


async def test_trace_store_keeps_polluted_evidence_out_of_quote_origin(hass):
    store = TraceStore(hass, "entry-polluted-evidence")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-poem",
            user_text="关关雎鸠，在河之洲，这句话是出自哪里？",
            assistant_text="这句诗出自《诗经·周南·关雎》。",
            route={"kind": "mid", "model": "mid-model"},
            latency_ms=120,
            status="complete",
            raw_payload={
                "speech": {"final": "这句诗出自《诗经·周南·关雎》。"},
                "grounding": {
                    "status": "ok",
                    "canonical_answers": ["《诗经·周南·关雎》"],
                    "evidence": [
                        {
                            "evidence_id": "ev-1",
                            "source_id": "https://example.test/guanju",
                            "evidence_type": "quote_origin",
                            "text": "《诗经·周南·关雎》",
                            "included_in_final": True,
                        },
                        {
                            "evidence_id": "ev-2",
                            "source_id": "https://example.test/guanju",
                            "evidence_type": "term_explanation_source",
                            "text": "《禽经》",
                            "included_in_final": False,
                        },
                        {
                            "evidence_id": "ev-3",
                            "source_id": "https://example.test/guanju",
                            "evidence_type": "term_explanation_source",
                            "text": "《尔雅》",
                            "included_in_final": False,
                        },
                    ],
                    "verifier": {"mode": "cheap_evidence"},
                },
                "messages": [],
            },
        ),
    )

    evidence = store.snapshot()["records"][0]["grounding"]["evidence"]
    by_text = {item["text"]: item for item in evidence}
    assert by_text["《禽经》"]["evidence_type"] == "term_explanation_source"
    assert by_text["《尔雅》"]["evidence_type"] == "term_explanation_source"
    assert not by_text["《禽经》"]["included_in_final"]
    assert not by_text["《尔雅》"]["included_in_final"]


async def test_trace_store_marks_non_search_home_control_run(hass):
    store = TraceStore(hass, "entry-home-control")
    await store.async_load()

    await store.async_record_turn(
        {
            CONF_DIAGNOSTIC_TRACES: True,
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        },
        TraceTurn(
            conversation_id="conv-home",
            user_text="打开客厅灯",
            assistant_text="好了。",
            route={"kind": "fast", "model": "fast-model"},
            latency_ms=300,
            status="complete",
            raw_payload={
                "input": {"text": "打开客厅灯", "conversation_id": "conv-home"},
                "speech": {"final": "好了。"},
                "timeline": [
                    {
                        "stage": "first_response",
                        "t_ms": 10,
                        "status": "ok",
                        "attrs": {"task_type": "home_control", "cue": "none"},
                    }
                ],
                "tool_events": [
                    {
                        "phase": "call",
                        "tool_call_id": "ha-1",
                        "name": "HassTurnOn",
                        "args": {"domain": "light", "area": "客厅"},
                    }
                ],
                "grounding": {"status": "not_required", "verifier": {}},
                "messages": [],
            },
        ),
    )

    record = store.snapshot()["records"][0]
    assert not record["debug_flags"]["search"]
    assert record["verifier_mode"] == "disabled"
    assert record["tools"][0]["name"] == "HassTurnOn"


async def test_trace_causal_chain_is_not_applicable_without_interrupt_evidence(hass):
    """Ordinary turns must not look broken by missing barge-in evidence."""
    store = TraceStore(hass, "entry-chain-not-applicable")
    await store.async_load()

    await store.async_record_turn(
        {CONF_DIAGNOSTIC_TRACES: True},
        TraceTurn(
            conversation_id="conv-plain",
            user_text="现在的时间。",
            assistant_text="状态：PM2.5 4.0 μg/m³。",
            route={"kind": "local_live_context"},
            latency_ms=322,
            status="complete",
            timeline=[
                {"stage": "received", "t_ms": 0, "status": "ok", "attrs": {}},
                {"stage": "route_decision", "t_ms": 216, "status": "ok", "attrs": {}},
                {"stage": "complete", "t_ms": 323, "status": "ok", "attrs": {}},
            ],
            raw_payload={"messages": []},
        ),
    )

    record = store.snapshot()["records"][0]
    chain = record["causal_chain"]
    assert chain["applicable"] is False
    assert chain["complete"] is False
    assert chain["missing_event_types"] == []


async def test_trace_timeline_final_span_closes_with_turn_latency(hass):
    store = TraceStore(hass, "entry-final-span")
    await store.async_load()

    await store.async_record_turn(
        {CONF_DIAGNOSTIC_TRACES: True},
        TraceTurn(
            conversation_id="conv-final-span",
            user_text="现在的时间。",
            assistant_text="状态：PM2.5 4.0 μg/m³。",
            route={"kind": "local_live_context"},
            latency_ms=322,
            status="complete",
            timeline=[
                {"stage": "received", "t_ms": 0, "status": "ok", "attrs": {}},
                {"stage": "complete", "t_ms": 300, "status": "ok", "attrs": {}},
            ],
            raw_payload={"messages": []},
        ),
    )

    spans = store.snapshot()["records"][0]["timeline_spans"]
    assert spans[-1]["stage"] == "complete"
    assert spans[-1]["duration_ms"] == 22


async def test_trace_record_exposes_one_glance_turn_summary(hass):
    store = TraceStore(hass, "entry-turn-summary")
    await store.async_load()

    await store.async_record_turn(
        {CONF_DIAGNOSTIC_TRACES: True},
        TraceTurn(
            conversation_id="conv-summary",
            user_text="卧室温度是多少？",
            assistant_text="卧室现在 24 度。",
            route={
                "kind": "local_live_context",
                "model": "live_context_renderer",
                "route_decision": {
                    "task_family": "home_state",
                    "task_type": "indoor_environment_query",
                    "matched_capability": "indoor_environment_query",
                    "next_action": "call_tool_then_local_render",
                },
            },
            latency_ms=88,
            status="complete",
            raw_payload={
                "tool_events": [
                    {
                        "name": "GetLiveContext",
                        "phase": "call",
                        "status": "ok",
                        "args": {"domain": "sensor"},
                        "result": {"success": True},
                    }
                ]
            },
        ),
    )

    summary = store.snapshot()["records"][0]["turn_summary"]
    assert summary["task_family"] == "home_state"
    assert summary["task_type"] == "indoor_environment_query"
    assert summary["route"] == "local_live_context"
    assert summary["tools"] == ["GetLiveContext"]
    assert summary["latency_ms"] == 88


def test_trace_bytes_budget_keeps_newest_within_ceiling(hass, monkeypatch):
    """Byte pruning drops oldest records when storage stays count-cheap."""
    store = traces_module.TraceStore(hass, "entry-bytes")

    # Production order is newest-first; inject exactly that shape.
    created_at = datetime.now(UTC).isoformat()
    store._records = [
        {
            "id": f"run-{i}",
            "created_at": created_at,
            "blob": "x" * 10_000,
        }
        for i in (2, 1, 0)
    ]
    monkeypatch.setattr(traces_module, "TRACE_BYTES_BUDGET", 15_000)
    store._prune(
        {
            CONF_TRACE_MAX_RUNS: 30,
            CONF_TRACE_RETENTION_HOURS: 24,
        }
    )

    # Newest-first: run-2 fits under the 15k budget; run-1 crosses it.
    assert [r["id"] for r in store._records] == ["run-2"]
    assert traces_module._record_bytes({"a": "x" * 4}) == 13


def test_trace_bytes_budget_respects_non_json_values(monkeypatch):
    """The helper never raises on non-JSON-safe values."""
    assert traces_module._record_bytes({"bad": object()}) == 0


async def test_trace_store_v2_compacts_dedups_checks_and_hydrates_losslessly(hass):
    checks = [
        {"id": f"chk-{i}", "status": "ok", "summary": "healthy " + ("x" * 60)}
        for i in range(12)
    ]
    hass.states.async_set(
        "sensor.kukui_diagnostic_snapshot",
        "ok",
        {
            "snapshot": {
                "schema_version": 1,
                "generated_at": "2026-11-29T10:00:00+00:00",
                "summary": {"state": "ok", "check_count": 12, "non_ok_count": 0},
                "checks": checks,
            }
        },
    )

    store = TraceStore(hass, "entry-v2")
    await store.async_load()
    options = {
        CONF_DIAGNOSTIC_TRACES: True,
        CONF_TRACE_MAX_RUNS: 10,
        CONF_TRACE_RETENTION_HOURS: 24,
    }
    for idx in range(3):
        recorder = VoiceRunRecorder()
        run_id = recorder.start(conversation_id="conv-v2", user_text=f"打开灯 {idx}")
        recorder.mark(run_id, "route_decision", attrs={"effective_text": f"打开灯 {idx}"})
        recorder.mark(
            run_id,
            "local_capability_execute",
            attrs={"service_calls": [{"domain": "light", "service": "turn_on"}]},
        )
        await store.async_record_turn(
            options,
            TraceTurn(
                conversation_id="conv-v2",
                user_text=f"打开灯 {idx}",
                assistant_text=f"已打开 {idx}。",
                run_id=run_id,
                route={"kind": "local_action", "model": "capability_executor", "terminal_outcome": "executed"},
                latency_ms=45,
                status="ok",
                raw_payload={"messages": [{"role": "user", "content": f"打开灯 {idx}"}]},
                timeline=recorder.finish(run_id, status="ok"),
            ),
        )

    status = store.storage_status()
    assert status["storage_format"] == traces_module.TRACE_STORAGE_FORMAT
    assert status["shared_checks_count"] == 1
    assert status["detail_compressed_bytes"] > 0

    reloaded = TraceStore(hass, "entry-v2")
    await reloaded.async_load()
    page = reloaded.query_runs(traces_module.RunQuery(limit=5, contains="打开灯 2"))
    assert len(page["records"]) == 1
    assert page["records"][0]["interaction"]["dispatches"] == [
        {"domain": "light", "service": "turn_on"}
    ]

    full = reloaded.snapshot()["records"][0]
    assert len(full["timeline"]) == 4
    assert len(full["timeline_spans"]) == 4
    assert len(full["event_stream"]) >= 4
    assert len(full["critical_path"]) == 4
    assert len(full["diagnostic_snapshot"]["checks"]) == 12


async def test_trace_store_migrates_legacy_v1_records_on_load(hass):
    store = TraceStore(hass, "entry-migrate")
    created_at = datetime.now(UTC).isoformat()
    legacy_record = {
        "schema_version": 1,
        "id": "legacy-1",
        "run_id": "legacy-1",
        "created_at": created_at,
        "conversation_id": "conv-legacy",
        "user_text": "你好",
        "assistant_text": "你好！",
        "final_speech_text": "你好！",
        "route": {"kind": "fast", "model": "m"},
        "route_decision": {"task_type": "chat"},
        "latency_ms": 20,
        "status": "ok",
        "timeline": [
            {
                "event_id": "ev-1",
                "turn_id": "legacy-1",
                "event_type": "gateway.received",
                "occurred_at": created_at,
                "monotonic_ms": 0,
                "payload": {"status": "ok"},
            }
        ],
        "event_stream": [
            {
                "event_id": "ev-1",
                "turn_id": "legacy-1",
                "event_type": "gateway.received",
                "occurred_at": created_at,
                "monotonic_ms": 0,
                "payload": {"status": "ok"},
            }
        ]
        * 5,
        "timeline_spans": [{"stage": "received", "start_ms": 0, "duration_ms": 20, "status": "ok", "attrs": {}}],
        "diagnostic_snapshot": {
            "available": True,
            "checks": [{"id": "c1", "status": "ok", "summary": "x" * 200} for _ in range(10)],
        },
        "errors": [],
        "tools": [],
        "raw_payload": None,
    }
    raw_before = len(traces_module.json.dumps({"records": [legacy_record]}))
    await store._store.async_save({"records": [legacy_record]})

    migrated = TraceStore(hass, "entry-migrate")
    await migrated.async_load()
    assert migrated.storage_status()["stored_bytes"] < raw_before
    hydrated = migrated.get_run("legacy-1")
    assert hydrated is not None
    assert len(hydrated["timeline"]) == 1
    assert len(hydrated["diagnostic_snapshot"]["checks"]) == 10


async def test_trace_store_debounced_save_flushes_and_forget_last_gcs_checks(hass):
    checks_a = [{"id": "a", "status": "ok", "summary": "first"}]
    checks_b = [{"id": "b", "status": "ok", "summary": "second"}]
    options = {CONF_DIAGNOSTIC_TRACES: True, CONF_TRACE_MAX_RUNS: 10, CONF_TRACE_RETENTION_HOURS: 24}

    store = TraceStore(hass, "entry-debounce", save_delay_s=60.0)
    await store.async_load()

    hass.states.async_set("sensor.kukui_diagnostic_snapshot", "ok", {"snapshot": {"checks": checks_a}})
    await store.async_record_turn(
        options,
        TraceTurn(conversation_id="c1", user_text="q1", assistant_text="a1", route={"kind": "fast"}, latency_ms=10, status="ok", raw_payload={}),
    )
    assert store._dirty is True

    await store.async_flush()
    assert store._dirty is False

    hass.states.async_set("sensor.kukui_diagnostic_snapshot", "ok", {"snapshot": {"checks": checks_b}})
    await store.async_record_turn(
        options,
        TraceTurn(conversation_id="c2", user_text="q2", assistant_text="a2", route={"kind": "fast"}, latency_ms=10, status="ok", raw_payload={}),
    )
    assert store.storage_status()["shared_checks_count"] == 2

    assert await store.async_forget_last("c2") is True
    assert store._dirty is False
    assert store.storage_status()["records"] == 1
    assert store.storage_status()["shared_checks_count"] == 1
