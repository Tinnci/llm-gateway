"""Tests for deterministic static context inventory answers."""

from __future__ import annotations

from dataclasses import replace

from homeassistant.components import conversation

from custom_components.llm_gateway.capabilities import decide_route
from custom_components.llm_gateway.static_context import (
    is_device_inventory_query,
    parse_static_devices,
    render_device_inventory_answer,
    render_scalar_state_answer,
    state_metrics_from_text,
)

STATIC_CONTEXT = (
    "Static Context: An overview of the areas and the devices in this smart "
    "home:\n"
    "- names: Homepod mini\n"
    "  domain: media_player\n"
    "  areas: 客厅\n"
    "- names: 客厅灯\n"
    "  domain: light\n"
    "  areas: 客厅\n"
    "- names: 彩光灯 灯\n"
    "  domain: light\n"
    "  areas: 客厅\n"
    "- names: 卧室空调\n"
    "  domain: climate\n"
    "  areas: 卧室\n"
    "- names: Yeelight 显示器挂灯 灯\n"
    "  domain: light\n"
    "  areas: 卧室\n"
    "- names: 米家循环扇 风扇\n"
    "  domain: fan\n"
    "  areas: 卧室\n"
    "- names: 静安天气 PM2.5\n"
    "  domain: sensor\n"
)
LIVE_CONTEXT_RESULT = {
    "success": True,
    "result": (
        "Live Context: An overview of the areas and the devices in this smart "
        "home:\n"
        "- names: zM1_AD46 PM2.5\n"
        "  domain: sensor\n"
        "  state: '10.0'\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: μg/m³\n"
        "- names: zM1_AD46 CO2\n"
        "  domain: sensor\n"
        "  state: unknown\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: ppm\n"
        "- names: zM1_AD46 TVOC\n"
        "  domain: sensor\n"
        "  state: unavailable\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: μg/m³\n"
        "- names: zM1_AD46 温度\n"
        "  domain: sensor\n"
        "  state: '25.5'\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: °C\n"
        "- names: zM1_AD46 湿度\n"
        "  domain: sensor\n"
        "  state: '80.2'\n"
        "  areas: 卧室\n"
        "  attributes:\n"
        "    unit_of_measurement: %\n"
    ),
}


def _content() -> list[conversation.Content]:
    return [conversation.SystemContent(content=STATIC_CONTEXT)]


def test_parse_static_devices_from_home_assistant_context() -> None:
    devices = parse_static_devices(STATIC_CONTEXT)

    assert len(devices) == 7
    assert devices[0].name == "Homepod mini"
    assert devices[0].domain == "media_player"
    assert devices[0].areas == ("客厅",)


def test_inventory_intent_uses_semantic_slots_not_exact_phrase_list() -> None:
    assert is_device_inventory_query("你现在接入了哪些东西？")
    assert is_device_inventory_query("家里有啥可以控制？")
    assert is_device_inventory_query("卧室都有啥？")
    assert not is_device_inventory_query("打开客厅灯")
    assert not is_device_inventory_query("今天天气怎么样？")
    assert not is_device_inventory_query("卧室温度是多少？")
    assert not is_device_inventory_query("静安天气 PM2.5 是多少？")


def test_render_inventory_summary_uses_natural_spoken_wording() -> None:
    answer = render_device_inventory_answer("你能看到哪些设备？", _content())

    assert answer
    assert "我能看到这些设备" in answer
    assert "客厅灯" in answer
    assert "卧室空调" in answer
    assert "没有权限" not in answer
    assert "已暴露给助手" not in answer


def test_render_inventory_filters_by_area() -> None:
    answer = render_device_inventory_answer("卧室有哪些设备？", _content())

    assert answer
    assert "卧室里" in answer
    assert "卧室空调" in answer
    assert "米家循环扇" in answer
    assert "客厅灯" not in answer


def test_render_inventory_filters_by_light_domain() -> None:
    answer = render_device_inventory_answer("有哪些灯？", _content())

    assert answer
    assert "我能看到的灯" in answer
    assert "客厅灯" in answer
    assert "Yeelight 显示器挂灯" in answer
    assert "卧室空调" not in answer
    assert "已暴露给助手" not in answer


def test_render_inventory_filters_weather_like_context() -> None:
    answer = render_device_inventory_answer("你能看到天气吗？", _content())

    assert answer
    assert "我能看到的天气" in answer
    assert "静安天气 PM2.5" in answer
    assert "已暴露给助手" not in answer


def test_render_inventory_lists_control_capabilities() -> None:
    answer = render_device_inventory_answer("你能控制什么？", _content())

    assert answer
    assert "我能控制" in answer
    assert "灯" in answer
    assert "空调" in answer
    assert "高风险设备仍需要先确认" in answer
    assert "已暴露给助手" not in answer


def test_render_inventory_empty_context_does_not_claim_permission_loss() -> None:
    answer = render_device_inventory_answer("你能看到哪些设备？", [])

    assert answer == "我暂时看不到设备列表。"


def test_render_scalar_state_answer_uses_live_context_readings() -> None:
    result = render_scalar_state_answer("查一下今天空气质量", LIVE_CONTEXT_RESULT)

    assert result
    assert "已暴露给助手" not in result.speech
    assert result.speech.startswith("空气质量：")
    assert "PM2.5 10.0 μg/m³" in result.speech
    assert "CO2" in result.speech
    assert "TVOC" in result.speech
    assert "当前不可用" in result.speech
    assert "温度" not in result.speech
    assert "湿度" not in result.speech
    assert result.trace_attrs()["llm_final_used"] is False


def test_render_scalar_state_answer_handles_temperature_query() -> None:
    result = render_scalar_state_answer(
        "卧室温度是多少",
        LIVE_CONTEXT_RESULT,
        task_type="home_state",
    )

    assert result
    assert result.speech == "卧室现在 25.5 度。"
    assert result.trace_attrs()["task_type"] == "home_state"


def test_render_scalar_state_answer_handles_climate_temperature_attributes() -> None:
    result = render_scalar_state_answer(
        "现在空调的温度是几度？",
        {
            "success": True,
            "result": (
                "Live Context:\n"
                "- names: 卧室空调\n"
                "  domain: climate\n"
                "  state: cool\n"
                "  areas: 卧室\n"
                "  attributes:\n"
                "    current_temperature: 27.8\n"
                "    temperature: 25.5\n"
            ),
        },
        task_type="home_state",
    )

    assert result
    assert result.speech == "卧室空调当前 27.8 度，设定 25.5 度。"
    assert result.trace_attrs()["metrics"] == ["temperature"]


def test_home_temperature_never_substitutes_a_device_target() -> None:
    result = render_scalar_state_answer(
        "家里温度是多少？",
        {
            "success": True,
            "result": (
                "Live Context:\n- names: 卧室空调\n"
                "  domain: climate\n  state: cool\n  areas: 卧室\n"
                "  attributes:\n    temperature: 16\n"
            ),
        },
        route_decision=decide_route("家里温度是多少？"),
    )

    assert result is not None
    assert result.answerable is False
    assert "16" not in result.speech


def test_home_summary_does_not_let_an_ac_hide_the_room_observation() -> None:
    text = "家里温度是多少？"
    result = render_scalar_state_answer(
        text,
        {
            "success": True,
            "result": (
                "Live Context:\n- names: 卧室空调\n"
                "  domain: climate\n  state: cool\n  areas: 卧室\n"
                "  attributes:\n    current_temperature: 24.4\n"
                "- names: 卧室温度\n  domain: sensor\n  state: '26.4'\n"
                "  areas: 卧室\n  attributes:\n    unit_of_measurement: °C\n"
            ),
        },
        route_decision=decide_route(text),
    )

    assert result is not None
    assert result.answerable
    assert "26.4" in result.speech
    assert "24.4" not in result.speech


def test_requesting_co2_and_eco2_keeps_both_measurements() -> None:
    assert state_metrics_from_text("卧室CO2和eCO2多少？") == ("co2", "eco2")


def test_room_query_prefers_room_sensor_over_device_internal_temperature() -> None:
    result = render_scalar_state_answer(
        "卧室现在多少度？",
        {
            "success": True,
            "result": (
                "Live Context:\n- names: 卧室空调\n"
                "  domain: climate\n  state: cool\n  areas: 卧室\n"
                "  attributes:\n    current_temperature: 24.4\n    temperature: 25\n"
                "- names: zM1 温度\n  domain: sensor\n  state: '26.4'\n"
                "  areas: 卧室\n  attributes:\n    unit_of_measurement: °C\n"
            ),
        },
        route_decision=decide_route("卧室现在多少度？"),
    )

    assert result is not None
    assert result.speech == "卧室现在 26.4 度。"
    assert result.answerable is True


def test_formaldehyde_is_not_tvoc_or_carbon_dioxide() -> None:
    result = render_scalar_state_answer(
        "卧室甲醛是多少？",
        {
            "success": True,
            "result": (
                "Live Context:\n- names: zM1 甲醛\n"
                "  domain: sensor\n  state: '0.02'\n  areas: 卧室\n"
                "  attributes:\n    unit_of_measurement: mg/m³\n"
            ),
        },
        route_decision=decide_route("卧室甲醛是多少？"),
    )

    assert result is not None
    assert result.answerable is True
    assert result.metrics == ("formaldehyde",)
    assert "甲醛 0.02 mg/m³" in result.speech
    assert "TVOC" not in result.speech


def test_render_scalar_state_answer_handles_humidity_query() -> None:
    result = render_scalar_state_answer(
        "卧室湿度多少",
        LIVE_CONTEXT_RESULT,
        task_type="home_state",
    )

    assert result
    assert result.speech == "卧室湿度现在 80.2%。"
    assert result.trace_attrs()["source"] == "GetLiveContext"


def test_air_quality_summary_does_not_hide_an_explicit_missing_co2_request():
    text = "卧室空气质量和CO2怎么样？"
    result = render_scalar_state_answer(
        text,
        {
            "success": True,
            "result": (
                "Live Context:\n- names: 卧室 PM2.5\n"
                "  domain: sensor\n  state: '8'\n  areas: 卧室\n"
                "  attributes:\n    unit_of_measurement: µg/m³\n"
            ),
        },
        route_decision=decide_route(text),
    )

    assert result is not None
    assert not result.answerable
    assert result.missing_requirements == ("co2",)
    assert "CO2" in result.speech


def test_render_scalar_state_answer_handles_unavailable_single_metric() -> None:
    result = render_scalar_state_answer(
        "客厅温度是多少",
        {
            "success": True,
            "result": (
                "Live Context:\n"
                "- names: 客厅温度\n"
                "  domain: sensor\n"
                "  state: unavailable\n"
                "  areas: 客厅\n"
                "  attributes:\n"
                "    unit_of_measurement: °C\n"
            ),
        },
        task_type="home_state",
    )

    assert result
    assert result.speech == "客厅温度当前不可用。"


def test_renderer_guard_rejects_forecast_from_current_sensor_snapshot() -> None:
    result = render_scalar_state_answer(
        "明天的天气怎么样？",
        {
            "success": True,
            "result": (
                "Live Context:\n"
                "- names: 卧室温度\n"
                "  domain: sensor\n"
                "  state: '25.5'\n"
                "  areas: 卧室\n"
                "  unit_of_measurement: °C\n"
            ),
        },
        task_type="weather_query",
        route_decision=decide_route("明天的天气怎么样？"),
    )

    assert result is not None
    assert result.speech == "我现在只能看到当前读数，还没有明天的预报数据。"
    trace = result.trace_attrs()
    assert trace["answerable"] is False
    assert trace["missing_requirements"] == ["forecast"]


def test_renderer_guard_rejects_outdoor_weather_from_indoor_snapshot() -> None:
    result = render_scalar_state_answer(
        "外面温度是多少？",
        {
            "success": True,
            "result": (
                "Live Context:\n"
                "- names: 卧室温度\n"
                "  domain: sensor\n"
                "  state: '25.5'\n"
                "  areas: 卧室\n"
                "  unit_of_measurement: °C\n"
            ),
        },
        task_type="outdoor_current_weather_query",
        route_decision=decide_route("外面温度是多少？"),
    )

    assert result is not None
    assert result.speech == "我现在只能看到当前室内读数，还没有室外天气数据。"
    trace = result.trace_attrs()
    assert trace["answerable"] is False
    assert trace["missing_requirements"] == ["outdoor_weather"]


def test_home_temperature_summary_lists_areas_and_skips_unavailable() -> None:
    result = render_scalar_state_answer(
        "家里的温度是什么样的？",
        {
            "success": True,
            "result": (
                "Live Context:\n"
                "- names: 卧室温度\n"
                "  domain: sensor\n"
                "  state: '25.5'\n"
                "  areas: 卧室\n"
                "  unit_of_measurement: °C\n"
                "- names: 客厅温度\n"
                "  domain: sensor\n"
                "  state: '24.1'\n"
                "  areas: 客厅\n"
                "  unit_of_measurement: °C\n"
                "- names: 厨房温度\n"
                "  domain: sensor\n"
                "  state: unavailable\n"
                "  areas: 厨房\n"
                "  unit_of_measurement: °C\n"
                "- names: 静安天气温度\n"
                "  domain: weather\n"
                "  state: '22'\n"
                "  areas:\n"
                "  unit_of_measurement: °C\n"
            ),
        },
        task_type="home_temperature_summary",
        route_decision=decide_route("家里的温度是什么样的？"),
    )

    assert result is not None
    assert result.speech == "家里温度：卧室 25.5 度，客厅 24.1 度，室外/静安 22 度。"
    trace = result.trace_attrs()
    assert trace["metrics"] == ["temperature"]
    assert trace["skipped_entities"] == ["厨房温度"]


def test_device_state_renderer_rejects_a_different_named_target() -> None:
    route = replace(
        decide_route("风扇开着吗？"),
        metadata={"domain": "fan", "device_hint": "吊扇", "area": ""},
    )
    result = render_scalar_state_answer(
        "吊扇开着吗？",
        {
            "success": True,
            "result": (
                "Live Context:\n- names: 客厅循环扇\n"
                "  domain: fan\n  state: on\n  areas: 客厅\n"
            ),
        },
        task_type="device_state_query",
        route_decision=route,
    )

    assert result is not None
    assert result.answerable is False
    assert result.target_covered is False
    assert result.outcome_reason == "requested_target_missing"


def test_render_room_list_answers_concisely_including_empty_known_areas() -> None:
    answer = render_device_inventory_answer(
        "家里一共有几个房间？",
        _content(),
        known_areas=("客厅", "厨房", "卧室", "卧室 2"),
    )

    assert answer == "家里共有4个房间：客厅、厨房、卧室、卧室 2。"
    assert (
        render_device_inventory_answer(
            "家里有哪些房间？",
            _content(),
            known_areas=("客厅", "厨房", "卧室", "卧室 2"),
        )
        == "家里共有4个房间：客厅、厨房、卧室、卧室 2。"
    )


def test_render_english_room_list_preserves_order_and_excludes_device_dump() -> None:
    content = [
        conversation.SystemContent(
            content=(
                "Static Context:\n"
                "- names: Bedroom Lamp\n"
                "  domain: light\n"
                "  areas: Bedroom\n"
            )
        )
    ]
    assert (
        render_device_inventory_answer(
            "How many rooms are there?",
            content,
            known_areas=("Living Room", "Bedroom"),
        )
        == "There are 2 rooms: Living Room, Bedroom."
    )
    assert "卧室里我能看到" in (
        render_device_inventory_answer("卧室有哪些设备？", _content()) or ""
    )
    assert "我能看到这些设备：" in (
        render_device_inventory_answer("家里有哪些设备？", _content()) or ""
    )


def test_render_inventory_uses_chinese_labels_for_water_heater_and_binary_sensor() -> (
    None
):
    content = [
        conversation.SystemContent(
            content=(
                "Static Context:\n"
                "- names: 热水器\n"
                "  domain: water_heater\n"
                "- names: 卧室门磁\n"
                "  domain: binary_sensor\n"
                "  areas: 卧室\n"
            )
        )
    ]
    answer = render_device_inventory_answer("你能看到哪些设备？", content)

    assert answer is not None
    assert "热水器1个" in answer
    assert "状态传感器1个" in answer
    assert "water_heater" not in answer
    assert "binary_sensor" not in answer


def test_high_risk_device_inventory_queries_route_locally_while_actions_confirm() -> (
    None
):
    for utterance, expected_task_type in (
        ("有哪些热水器？", "domain_inventory_query"),
        ("有哪些门锁？", "domain_inventory_query"),
        ("全屋有哪些设备？", "device_inventory_query"),
    ):
        route = decide_route(utterance)
        assert route.route == "local_static_context", utterance
        assert route.task_type == expected_task_type, utterance
        assert route.requires_user_confirmation is False

    for control_utterance in ("打开热水器", "打开前门门锁", "关闭全屋灯光"):
        route = decide_route(control_utterance)
        assert route.task_type == "high_risk", control_utterance
        assert route.next_action == "ask_confirmation"
        assert route.requires_user_confirmation is True
