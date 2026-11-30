"""HA weather context provider.

This module is the seam between semantic weather capabilities and concrete Home
Assistant weather providers such as the tianqi integration. Callers should not
need to know whether weather data came from a weather entity, tianqi attributes,
or a future adapter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

WeatherForecastType = Literal["daily", "hourly"]
WeatherMetric = Literal[
    "weather",
    "temperature",
    "humidity",
    "pressure",
    "wind_speed",
    "visibility",
]

WEATHER_DOMAIN = "weather"
GET_FORECASTS_SERVICE = "get_forecasts"
UNAVAILABLE_STATES = {"", "unknown", "unavailable", "none", "null"}

CONDITION_LABELS = {
    "clear-night": "晴",
    "cloudy": "多云",
    "exceptional": "极端天气",
    "fog": "有雾",
    "hail": "冰雹",
    "lightning": "雷电",
    "lightning-rainy": "雷雨",
    "partlycloudy": "多云",
    "pouring": "大雨",
    "rainy": "有雨",
    "snowy": "下雪",
    "snowy-rainy": "雨夹雪",
    "sunny": "晴",
    "windy": "有风",
    "windy-variant": "大风",
}
CONDITION_LABELS_EN = {
    "clear-night": "clear",
    "cloudy": "cloudy",
    "exceptional": "extreme weather",
    "fog": "foggy",
    "hail": "hailing",
    "lightning": "thunderstorm",
    "lightning-rainy": "thunderstorms",
    "partlycloudy": "partly cloudy",
    "pouring": "heavy rain",
    "rainy": "rainy",
    "snowy": "snowy",
    "snowy-rainy": "sleet",
    "sunny": "sunny",
    "windy": "windy",
    "windy-variant": "windy",
}
_LOCATION_EN_MAP = {
    "静安": "Jing'an",
    "上海": "Shanghai",
    "浦东": "Pudong",
    "北京": "Beijing",
    "当地": "Local",
}


@dataclass(frozen=True, slots=True)
class CurrentWeather:
    """Normalized current weather readings."""

    condition: str = ""
    condition_text: str = ""
    temperature: float | None = None
    temperature_unit: str = "°C"
    humidity: float | None = None
    pressure: float | None = None
    pressure_unit: str = ""
    wind_bearing: str = ""
    wind_speed: float | None = None
    wind_speed_unit: str = ""
    visibility: float | None = None
    visibility_unit: str = ""
    updated_time: str = ""


@dataclass(frozen=True, slots=True)
class WeatherNowcast:
    """Short-horizon weather hints exposed by providers such as tianqi."""

    minutely: str = ""
    hourly_hint: str = ""
    keypoint: str = ""
    alert: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WeatherForecast:
    """One normalized forecast row."""

    datetime: str = ""
    condition: str = ""
    condition_text: str = ""
    temperature: float | None = None
    templow: float | None = None
    humidity: float | None = None
    precipitation: float | None = None
    wind_bearing: str = ""
    wind_speed: float | None = None


@dataclass(frozen=True, slots=True)
class WeatherForecasts:
    """Forecast rows grouped by provider horizon."""

    daily: tuple[WeatherForecast, ...] = ()
    hourly: tuple[WeatherForecast, ...] = ()


@dataclass(frozen=True, slots=True)
class WeatherContext:
    """Normalized weather context for answer rendering and tracing."""

    source: str
    provider: str
    entity_id: str
    location: str
    current: CurrentWeather
    nowcast: WeatherNowcast
    forecasts: WeatherForecasts = field(default_factory=WeatherForecasts)
    evidence: tuple[str, ...] = ()

    def trace_attrs(self) -> dict[str, Any]:
        """Return compact trace attrs for the Voice Harness."""
        return {
            "source": self.source,
            "provider": self.provider,
            "entity_id": self.entity_id,
            "location": self.location,
            "current": {
                "condition": self.current.condition,
                "condition_text": self.current.condition_text,
                "temperature": self.current.temperature,
                "temperature_unit": self.current.temperature_unit,
                "humidity": self.current.humidity,
                "wind_bearing": self.current.wind_bearing,
                "wind_speed": self.current.wind_speed,
                "wind_speed_unit": self.current.wind_speed_unit,
                "updated_time": self.current.updated_time,
            },
            "nowcast": {
                "minutely": self.nowcast.minutely,
                "hourly_hint": self.nowcast.hourly_hint,
                "keypoint": self.nowcast.keypoint,
            },
            "forecast_counts": {
                "daily": len(self.forecasts.daily),
                "hourly": len(self.forecasts.hourly),
            },
            "evidence": list(self.evidence),
        }


class WeatherContextProvider:
    """Resolve HA weather entities into normalized weather context."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def async_get_current(
        self,
        *,
        location_hint: str = "",
    ) -> WeatherContext | None:
        """Return current weather from the best matching HA weather entity."""
        state = self._select_weather_state(location_hint=location_hint)
        if state is None:
            return None
        return self._context_from_state(
            state, evidence=("weather_entity:" + state.entity_id,)
        )

    async def async_get_forecast(
        self,
        *,
        location_hint: str = "",
        forecast_type: WeatherForecastType = "daily",
    ) -> WeatherContext | None:
        """Return current weather plus forecast rows from HA weather service."""
        state = self._select_weather_state(location_hint=location_hint)
        if state is None:
            return None
        context = self._context_from_state(
            state, evidence=("weather_entity:" + state.entity_id,)
        )
        forecasts = await self._async_call_forecasts(state.entity_id, forecast_type)
        if forecasts is None:
            return context
        grouped = (
            WeatherForecasts(daily=forecasts)
            if forecast_type == "daily"
            else WeatherForecasts(hourly=forecasts)
        )
        return WeatherContext(
            source=context.source,
            provider=context.provider,
            entity_id=context.entity_id,
            location=context.location,
            current=context.current,
            nowcast=context.nowcast,
            forecasts=grouped,
            evidence=(
                *context.evidence,
                f"weather_forecast:{forecast_type}",
            ),
        )

    def _select_weather_state(self, *, location_hint: str) -> State | None:
        requested_location = _normalize(location_hint)
        states = [
            state
            for state in self._hass.states.async_all(WEATHER_DOMAIN)
            if _state_is_available(state.state)
            and (
                not requested_location
                or requested_location
                in _normalize(
                    f"{state.entity_id} {state.attributes.get('friendly_name', '')}"
                )
            )
        ]
        if not states:
            return None
        return max(
            states,
            key=lambda state: _weather_state_score(
                self._hass,
                state,
                location_hint=location_hint,
            ),
        )

    def _context_from_state(
        self,
        state: State,
        *,
        evidence: tuple[str, ...],
    ) -> WeatherContext:
        attrs = state.attributes
        condition = str(state.state or "")
        condition_text = str(attrs.get("condition_desc") or _condition_label(condition))
        return WeatherContext(
            source="ha_weather",
            provider=_provider_for_entity(self._hass, state.entity_id),
            entity_id=state.entity_id,
            location=_location_for_state(state),
            current=CurrentWeather(
                condition=condition,
                condition_text=condition_text,
                temperature=_float_or_none(attrs.get("temperature")),
                temperature_unit=str(attrs.get("temperature_unit") or "°C"),
                humidity=_float_or_none(attrs.get("humidity")),
                pressure=_float_or_none(attrs.get("pressure")),
                pressure_unit=str(attrs.get("pressure_unit") or ""),
                wind_bearing=str(attrs.get("wind_bearing") or ""),
                wind_speed=_float_or_none(attrs.get("wind_speed")),
                wind_speed_unit=str(attrs.get("wind_speed_unit") or ""),
                visibility=_float_or_none(attrs.get("visibility")),
                visibility_unit=str(attrs.get("visibility_unit") or ""),
                updated_time=str(attrs.get("updated_time") or ""),
            ),
            nowcast=WeatherNowcast(
                minutely=str(attrs.get("forecast_minutely") or ""),
                hourly_hint=str(attrs.get("forecast_hourly") or ""),
                keypoint=str(attrs.get("forecast_keypoint") or ""),
                alert=attrs.get("forecast_alert")
                if isinstance(attrs.get("forecast_alert"), dict)
                else {},
            ),
            evidence=(
                *evidence,
                f"provider:{_provider_for_entity(self._hass, state.entity_id)}",
            ),
        )

    async def _async_call_forecasts(
        self,
        entity_id: str,
        forecast_type: WeatherForecastType,
    ) -> tuple[WeatherForecast, ...] | None:
        if not self._hass.services.has_service(WEATHER_DOMAIN, GET_FORECASTS_SERVICE):
            return None
        try:
            response = await self._hass.services.async_call(
                WEATHER_DOMAIN,
                GET_FORECASTS_SERVICE,
                {ATTR_ENTITY_ID: entity_id, "type": forecast_type},
                blocking=True,
                return_response=True,
            )
        except (HomeAssistantError, ValueError, TypeError):
            return None
        raw_forecasts = _forecast_rows_from_response(response, entity_id)
        return tuple(_forecast_from_row(row) for row in raw_forecasts)


def render_weather_context_answer(
    context: WeatherContext,
    *,
    time_horizon: str,
    requested_metric: WeatherMetric | Literal[""] = "",
    language: str = "zh",
) -> str:
    """Render a concise spoken weather answer."""
    if time_horizon in {"tomorrow", "future"} and context.forecasts.daily:
        forecast = _forecast_for_horizon(context.forecasts.daily, time_horizon)
        return _render_forecast_answer(
            context.location,
            forecast,
            time_horizon=time_horizon,
            language=language,
        )
    return _render_current_answer(
        context, requested_metric=requested_metric, language=language
    )


_WIND_BEARING_EN: dict[str, str] = {
    "东风": "east",
    "南风": "south",
    "西风": "west",
    "北风": "north",
    "东南风": "southeast",
    "西南风": "southwest",
    "东北风": "northeast",
    "西北风": "northwest",
}


def format_forecast_for_llm(
    context: WeatherContext,
    *,
    time_horizon: str = "tomorrow",
    language: str = "zh",
) -> str:
    """Return a factual weather forecast summary for compound LLM advice turns."""
    forecasts = context.forecasts.daily
    if not forecasts:
        return ""
    forecast = _forecast_for_horizon(forecasts, time_horizon)
    is_en = language == "en"
    loc = _location_en(context.location) if is_en else context.location
    condition = (
        _condition_en(forecast.condition, forecast.condition_text)
        if is_en
        else (forecast.condition_text or _condition_label(forecast.condition))
    )
    parts = [f"location={loc}", f"horizon={time_horizon}", f"condition={condition}"]
    if forecast.templow is not None and forecast.temperature is not None:
        parts.append(
            f"temp_range={_format_number(forecast.templow)}..{_format_number(forecast.temperature)}C"
        )
    elif forecast.temperature is not None:
        parts.append(f"temp={_format_number(forecast.temperature)}C")
    if forecast.humidity is not None:
        parts.append(f"humidity={_format_number(forecast.humidity)}%")
    if forecast.precipitation is not None:
        parts.append(f"precipitation={_format_number(forecast.precipitation)}mm")
    if forecast.wind_bearing:
        bearing = (
            _WIND_BEARING_EN.get(forecast.wind_bearing, forecast.wind_bearing)
            if is_en
            else forecast.wind_bearing
        )
        wind = bearing
        if forecast.wind_speed is not None:
            wind += f" {_format_number(forecast.wind_speed)}km/h"
        parts.append(f"wind={wind}")
    return ", ".join(parts)


def _location_en(location: str) -> str:
    return _LOCATION_EN_MAP.get(location, location)


def _condition_en(condition: str, condition_text: str) -> str:
    if mapped := CONDITION_LABELS_EN.get(condition):
        return mapped
    return {
        "晴": "clear",
        "多云": "partly cloudy",
        "阴": "overcast",
        "小雨": "light rain",
        "中雨": "moderate rain",
        "大雨": "heavy rain",
        "雨": "rainy",
        "雷阵雨": "thunderstorms",
    }.get(condition_text, condition or "clear")


def _translate_minutely_en(minutely: str) -> str:
    text = minutely.strip()
    if not text:
        return ""
    if "不会下雨" in text:
        return "No rain expected in the next 2 hours."
    return text


def _render_forecast_answer(
    location: str,
    forecast: WeatherForecast,
    *,
    time_horizon: str,
    language: str = "zh",
) -> str:
    if language == "en":
        loc_en = _location_en(location)
        horizon_en = "tomorrow" if time_horizon == "tomorrow" else "upcoming forecast"
        cond_en = _condition_en(forecast.condition, forecast.condition_text)
        parts = [f"{loc_en} {horizon_en}: {cond_en}"]
        if forecast.templow is not None and forecast.temperature is not None:
            parts.append(
                f"{_format_number(forecast.templow)} to {_format_number(forecast.temperature)}°C"
            )
        elif forecast.temperature is not None:
            parts.append(f"{_format_number(forecast.temperature)}°C")
        if forecast.humidity is not None:
            parts.append(f"humidity {_format_number(forecast.humidity)}%")
        if forecast.precipitation is not None and forecast.precipitation > 0:
            parts.append(f"precipitation {_format_number(forecast.precipitation)} mm")
        return ", ".join(parts) + "."
    label = "明天" if time_horizon == "tomorrow" else "未来"
    condition = forecast.condition_text or _condition_label(forecast.condition)
    parts = [f"{location}{label}天气：{condition}"]
    if forecast.templow is not None and forecast.temperature is not None:
        low = _format_number(forecast.templow)
        high = _format_number(forecast.temperature)
        parts.append(f"{low} 到 {high} 度")
    elif forecast.temperature is not None:
        parts.append(f"{_format_number(forecast.temperature)} 度")
    if forecast.precipitation is not None:
        parts.append(f"降水 {_format_number(forecast.precipitation)} 毫米")
    if forecast.humidity is not None:
        parts.append(f"湿度 {_format_number(forecast.humidity)}%")
    if forecast.wind_bearing:
        parts.append(forecast.wind_bearing)
    return "，".join(parts) + "。"


def _render_current_answer(
    context: WeatherContext,
    *,
    requested_metric: WeatherMetric | Literal[""] = "",
    language: str = "zh",
) -> str:
    current = context.current
    metric_answer = _render_current_metric(
        context, requested_metric, language=language
    )
    if metric_answer:
        return metric_answer
    if language == "en":
        loc_en = _location_en(context.location)
        if requested_metric and requested_metric != "weather":
            return f"{loc_en} has no {requested_metric.replace('_', ' ')} data right now."
        cond_en = _condition_en(current.condition, current.condition_text)
        parts = [f"{loc_en} is currently {cond_en}"]
        if current.temperature is not None:
            parts.append(f"{_format_number(current.temperature)}°C")
        if current.humidity is not None:
            parts.append(f"humidity {_format_number(current.humidity)}%")
        if current.wind_speed is not None:
            unit = current.wind_speed_unit or "km/h"
            parts.append(f"wind {_format_number(current.wind_speed)} {unit}")
        speech = ", ".join(parts) + "."
        if note_en := _translate_minutely_en(context.nowcast.minutely):
            speech += f" {note_en}"
        return speech
    if requested_metric and requested_metric != "weather":
        metric_label = _weather_metric_label(requested_metric)
        return f"{context.location}当前没有可用的{metric_label}数据。"
    condition = current.condition_text or _condition_label(current.condition)
    parts = [f"{context.location}现在{condition}"]
    if current.temperature is not None:
        parts.append(f"{_format_number(current.temperature)} 度")
    if current.humidity is not None:
        parts.append(f"湿度 {_format_number(current.humidity)}%")
    if current.wind_bearing:
        wind = current.wind_bearing
        if current.wind_speed is not None:
            speed = _format_number(current.wind_speed)
            unit = current.wind_speed_unit or "km/h"
            wind += f"，风速 {speed} {unit}"
        parts.append(wind)
    if current.visibility is not None:
        visibility = _format_number(current.visibility)
        unit = current.visibility_unit or "km"
        parts.append(f"能见度 {visibility} {unit}")
    speech = "，".join(parts) + "。"
    if context.nowcast.minutely:
        speech += context.nowcast.minutely
        if not speech.endswith(("。", "！", "？", ".", "!", "?")):
            speech += "。"
    if context.nowcast.keypoint:
        speech += f"提示：{context.nowcast.keypoint}"
        if not speech.endswith(("。", "！", "？", ".", "!", "?")):
            speech += "。"
    return speech


def _render_current_metric(
    context: WeatherContext, requested_metric: str, *, language: str = "zh"
) -> str:
    current = context.current
    location = _location_en(context.location) if language == "en" else context.location
    if language == "en":
        if requested_metric == "temperature" and current.temperature is not None:
            return f"It's currently {_format_number(current.temperature)}°C in {location}."
        if requested_metric == "humidity" and current.humidity is not None:
            return f"Humidity in {location} is {_format_number(current.humidity)}%."
        if requested_metric == "pressure" and current.pressure is not None:
            unit = current.pressure_unit or "hPa"
            return f"Pressure in {location} is {_format_number(current.pressure)} {unit}."
        if requested_metric == "wind_speed" and current.wind_speed is not None:
            unit = current.wind_speed_unit or "km/h"
            return f"Wind speed in {location} is {_format_number(current.wind_speed)} {unit}."
        if requested_metric == "visibility" and current.visibility is not None:
            unit = current.visibility_unit or "km"
            return f"Visibility in {location} is {_format_number(current.visibility)} {unit}."
        return ""
    if requested_metric == "temperature" and current.temperature is not None:
        return f"{location}现在 {_format_number(current.temperature)} 度。"
    if requested_metric == "humidity" and current.humidity is not None:
        return f"{location}现在湿度 {_format_number(current.humidity)}%。"
    if requested_metric == "pressure" and current.pressure is not None:
        unit = current.pressure_unit or "hPa"
        return f"{location}现在气压 {_format_number(current.pressure)} {unit}。"
    if requested_metric == "wind_speed" and current.wind_speed is not None:
        direction = current.wind_bearing or "风"
        speed = _format_number(current.wind_speed)
        unit = current.wind_speed_unit or "km/h"
        return f"{location}现在{direction}，风速 {speed} {unit}。"
    if requested_metric == "visibility" and current.visibility is not None:
        unit = current.visibility_unit or "km"
        return f"{location}现在能见度 {_format_number(current.visibility)} {unit}。"
    return ""


def _weather_metric_label(metric: str) -> str:
    return {
        "temperature": "温度",
        "humidity": "湿度",
        "pressure": "气压",
        "wind_speed": "风速",
        "visibility": "能见度",
    }.get(metric, "天气指标")


def _weather_state_score(
    hass: HomeAssistant,
    state: State,
    *,
    location_hint: str,
) -> tuple[int, int, str]:
    attrs = state.attributes
    name = str(attrs.get("friendly_name") or state.entity_id)
    normalized_hint = _normalize(location_hint)
    searchable = _normalize(f"{state.entity_id} {name}")
    platform = _provider_for_entity(hass, state.entity_id)
    hint_score = 10 if normalized_hint and normalized_hint in searchable else 0
    provider_score = 3 if platform == "tianqi" else 0
    feature_score = int(attrs.get("supported_features") or 0)
    return (hint_score + provider_score, feature_score, state.entity_id)


def _provider_for_entity(hass: HomeAssistant, entity_id: str) -> str:
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    if entry is not None and entry.platform:
        return str(entry.platform)
    return "ha_weather"


def _location_for_state(state: State) -> str:
    friendly = str(state.attributes.get("friendly_name") or "")
    value = friendly or state.entity_id.removeprefix(f"{WEATHER_DOMAIN}.")
    for suffix in ("天气", " 静安"):
        value = value.replace(suffix, " ")
    parts = [part for part in value.replace("_", " ").split() if part]
    if not parts:
        return "当地"
    if "静安" in friendly:
        return "静安"
    return parts[0]


def _forecast_rows_from_response(
    response: object,
    entity_id: str,
) -> list[dict[str, Any]]:
    if not isinstance(response, dict):
        return []
    payload = response.get(entity_id)
    if isinstance(payload, dict) and isinstance(payload.get("forecast"), list):
        return [row for row in payload["forecast"] if isinstance(row, dict)]
    service_response = response.get("service_response")
    if isinstance(service_response, dict):
        nested = service_response.get(entity_id)
        if isinstance(nested, dict) and isinstance(nested.get("forecast"), list):
            return [row for row in nested["forecast"] if isinstance(row, dict)]
    return []


def _forecast_from_row(row: dict[str, Any]) -> WeatherForecast:
    condition = str(row.get("condition") or "")
    return WeatherForecast(
        datetime=str(row.get("datetime") or ""),
        condition=condition,
        condition_text=_condition_label(condition),
        temperature=_float_or_none(row.get("temperature")),
        templow=_float_or_none(row.get("templow")),
        humidity=_float_or_none(row.get("humidity")),
        precipitation=_float_or_none(row.get("precipitation")),
        wind_bearing=str(row.get("wind_bearing") or ""),
        wind_speed=_float_or_none(row.get("wind_speed")),
    )


def _forecast_for_horizon(
    forecasts: tuple[WeatherForecast, ...],
    time_horizon: str,
) -> WeatherForecast:
    if time_horizon == "tomorrow":
        target = dt_util.now().date() + timedelta(days=1)
        exact = _first_forecast_on_date(forecasts, target)
        if exact is not None:
            return exact
        future = _first_forecast_after_date(forecasts, target)
        if future is not None:
            return future
    return forecasts[0]


def _first_forecast_on_date(
    forecasts: tuple[WeatherForecast, ...],
    target: date,
) -> WeatherForecast | None:
    for forecast in forecasts:
        forecast_date = _forecast_date(forecast)
        if forecast_date == target:
            return forecast
    return None


def _first_forecast_after_date(
    forecasts: tuple[WeatherForecast, ...],
    target: date,
) -> WeatherForecast | None:
    for forecast in forecasts:
        forecast_date = _forecast_date(forecast)
        if forecast_date is not None and forecast_date >= target:
            return forecast
    return None


def _forecast_date(forecast: WeatherForecast) -> date | None:
    raw = forecast.datetime.strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError:
        return None


def _state_is_available(value: str) -> bool:
    return str(value or "").strip().lower() not in UNAVAILABLE_STATES


def _condition_label(condition: str) -> str:
    return CONDITION_LABELS.get(str(condition or ""), str(condition or "天气"))


def _float_or_none(value: object) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _normalize(value: str) -> str:
    return (
        str(value or "")
        .strip()
        .lower()
        .replace(" ", "")
        .replace("_", "")
        .replace(".", "")
    )
