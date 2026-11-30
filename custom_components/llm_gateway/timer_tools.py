"""Reactive kitchen/household timer tools and helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Context

from .coeffect_registry import CapabilityPlugin
from .genui_tools import async_publish_ui_card

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

TIMER_TOOL_NAME = "timer_control"


def _parse_hhmmss_seconds(text: object) -> int | None:
    raw = str(text or "").strip()
    if not raw or ":" not in raw:
        return None
    parts = raw.split(":")
    try:
        nums = [int(float(p)) for p in parts]
    except ValueError:
        return None
    if len(nums) == 3:
        return max(0, nums[0] * 3600 + nums[1] * 60 + nums[2])
    if len(nums) == 2:
        return max(0, nums[0] * 60 + nums[1])
    return None


def compute_timer_remaining_seconds(
    st: Any, now_utc: datetime | None = None
) -> int | None:
    """Compute live remaining seconds for a HA timer state."""
    if st is None:
        return None
    attrs = getattr(st, "attributes", None) or {}
    state_str = str(getattr(st, "state", "") or "")
    if state_str == "active":
        finishes_raw = str(attrs.get("finishes_at") or "").strip()
        if finishes_raw:
            try:
                finishes_dt = datetime.fromisoformat(finishes_raw)
                if finishes_dt.tzinfo is None:
                    finishes_dt = finishes_dt.replace(tzinfo=UTC)
                cur = now_utc or datetime.now(UTC)
                return max(0, round((finishes_dt - cur).total_seconds()))
            except ValueError:
                pass
    rem_sec = _parse_hhmmss_seconds(attrs.get("remaining"))
    if rem_sec is not None:
        return rem_sec
    return _parse_hhmmss_seconds(attrs.get("duration"))


def format_timer_remaining(st: Any, now_utc: datetime | None = None) -> str:
    """Return live HH:MM:SS string for a HA timer state."""
    secs = compute_timer_remaining_seconds(st, now_utc=now_utc)
    if secs is not None and secs > 0:
        return format_hhmmss(secs)
    if str(getattr(st, "state", "") or "") == "active":
        return "00:00:00"
    attrs = getattr(st, "attributes", None) or {}
    return str(attrs.get("remaining") or attrs.get("duration") or "--:--:--")


def format_timer_remaining_zh(secs: int | None) -> str:
    """Format remaining timer seconds cleanly for Chinese spoken replies."""
    if secs is None or secs <= 0:
        return "即将结束"
    total = max(1, int(secs))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m}分" if m else f"{h}小时"
    if m > 0:
        return f"{m}分{s}秒" if s else f"{m}分钟"
    return f"{s}秒"


def resolve_timer_entity_id(
    hass: HomeAssistant, hint: str = "", *, prefer_active: bool = False
) -> str:
    """Resolve target timer.* entity using explicit hint or state priority."""
    states = list(hass.states.async_all("timer"))
    if not states:
        return ""
    norm = str(hint or "").strip().casefold()
    if norm:
        if norm.startswith("timer.") and hass.states.get(norm) is not None:
            return norm
        for st in states:
            name = str(st.attributes.get("friendly_name") or st.entity_id).casefold()
            if norm in name or norm in st.entity_id.casefold():
                return st.entity_id
        if any(w in norm for w in ("厨房", "做饭", "煲汤", "煮", "kitchen")):
            for st in states:
                if "kitchen" in st.entity_id or "厨房" in str(st.attributes.get("friendly_name") or ""):
                    return st.entity_id
        if any(w in norm for w in ("家庭", "客厅", "household")):
            for st in states:
                if "household" in st.entity_id or "家庭" in str(st.attributes.get("friendly_name") or ""):
                    return st.entity_id
    if prefer_active:
        active = next((st for st in states if st.state == "active"), None)
        if active is not None:
            return active.entity_id
        paused = next((st for st in states if st.state == "paused"), None)
        if paused is not None:
            return paused.entity_id
        return states[0].entity_id
    idle = next((st for st in states if st.state == "idle"), None)
    return (idle or states[0]).entity_id


def resolve_timer_entity_ids(
    hass: HomeAssistant,
    hint: str = "",
    *,
    prefer_active: bool = False,
    match_all: bool = False,
) -> list[str]:
    """Resolve one or all matching timer.* entity IDs."""
    states = list(hass.states.async_all("timer"))
    if not states:
        return []
    if match_all:
        if prefer_active:
            running = [st.entity_id for st in states if st.state in {"active", "paused"}]
            return running
        return [st.entity_id for st in states]
    eid = resolve_timer_entity_id(hass, hint, prefer_active=prefer_active)
    return [eid] if eid else []


def format_hhmmss(seconds: int) -> str:
    sec = max(1, int(seconds))
    td = timedelta(seconds=sec)
    total = int(td.total_seconds())
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


async def async_publish_timer_card(hass: HomeAssistant) -> None:
    """Push entity-bound reactive GenUI timer status card."""
    items = []
    bindings = []
    now_utc = datetime.now(UTC)
    for st in list(hass.states.async_all("timer"))[:4]:
        name = str(st.attributes.get("friendly_name") or st.entity_id)
        rem = format_timer_remaining(st, now_utc=now_utc)
        tone = "accent" if st.state == "active" else "warning" if st.state == "paused" else "muted"
        items.append({"label": name, "value": f"{st.state} ({rem})", "tone": tone})
        bind: dict[str, Any] = {
            "entity_id": st.entity_id,
            "domain": "timer",
            "label": name,
            "state": st.state,
            "remaining": rem,
        }
        finishes_at = str(st.attributes.get("finishes_at") or "").strip()
        if finishes_at:
            bind["finishes_at"] = finishes_at
        bindings.append(bind)
    if not items:
        return
    await async_publish_ui_card(
        hass,
        {
            "title": "家庭计时器",
            "ttl_s": 45,
            "blocks": [{"type": "stat_row", "items": items}],
            "bindings": bindings,
        },
    )


def _timer_specs(hass: HomeAssistant | None) -> list[dict[str, Any]]:
    if hass is None:
        return []
    return [
        {
            "type": "function",
            "function": {
                "name": TIMER_TOOL_NAME,
                "description": "Start, pause, resume, cancel, or inspect a household or kitchen timer.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["start", "pause", "resume", "cancel", "status"]},
                        "duration_seconds": {"type": "integer", "description": "Duration in seconds when action=='start'."},
                        "name": {"type": "string", "description": "Optional timer name or area (e.g. '厨房')."},
                    },
                    "required": ["action"],
                },
            },
        }
    ]


async def async_execute_timer_tool(
    hass: HomeAssistant, _opts: dict[str, Any], call: Any
) -> dict[str, Any]:
    """Execute timer_control tool call."""
    args = dict(getattr(call, "tool_args", None) or {})
    action = str(args.get("action") or "status").strip()
    hint = str(args.get("name") or "")
    prefer_active = action in {"cancel", "pause", "resume", "status"}
    match_all = action == "cancel" and (
        bool(args.get("all"))
        or any(w in hint.casefold() for w in ("所有", "全部", "all"))
    )
    eids = resolve_timer_entity_ids(
        hass, hint, prefer_active=prefer_active, match_all=match_all
    )
    if match_all and not eids:
        await async_publish_timer_card(hass)
        return {"ok": True, "cancelled": [], "message": "目前没有活跃的计时器。"}
    if not eids:
        eid = resolve_timer_entity_id(hass, hint, prefer_active=prefer_active)
        if not eid:
            return {"error": "no_timer_configured"}
        eids = [eid]

    eid = eids[0]
    if action == "start":
        sec = max(1, int(args.get("duration_seconds") or 300))
        await hass.services.async_call(
            "timer", "start", {"entity_id": eid, "duration": format_hhmmss(sec)}, blocking=True, context=Context()
        )
    elif action == "pause":
        await hass.services.async_call("timer", "pause", {"entity_id": eid}, blocking=True, context=Context())
    elif action == "resume":
        await hass.services.async_call("timer", "start", {"entity_id": eid}, blocking=True, context=Context())
    elif action == "cancel":
        for target_eid in eids:
            await hass.services.async_call(
                "timer", "cancel", {"entity_id": target_eid}, blocking=True, context=Context()
            )

    await async_publish_timer_card(hass)
    now_utc = datetime.now(UTC)
    if action == "status":
        timers = []
        for st in hass.states.async_all("timer"):
            secs = compute_timer_remaining_seconds(st, now_utc=now_utc)
            timers.append(
                {
                    "entity_id": st.entity_id,
                    "name": str(st.attributes.get("friendly_name") or st.entity_id),
                    "state": st.state,
                    "remaining": format_timer_remaining(st, now_utc=now_utc),
                    "remaining_seconds": secs,
                }
            )
        active_count = sum(1 for t in timers if t["state"] in {"active", "paused"})
        return {"ok": True, "active_count": active_count, "timers": timers}

    st = hass.states.get(eid)
    return {
        "ok": True,
        "entity_id": eid,
        "entity_ids": eids,
        "state": st.state if st else "unknown",
        "remaining": format_timer_remaining(st, now_utc=now_utc) if st else "",
        "attributes": dict(st.attributes) if st else {},
    }


TIMER_PLUGIN = CapabilityPlugin(
    name=TIMER_TOOL_NAME,
    spoken_hint="我设置一下计时器。",
    required_domains=("timer",),
    required_services=(("timer", "start"),),
    allowed_task_families=("timer_control", "home_control", "home_state"),
    build_specs=_timer_specs,
    execute=async_execute_timer_tool,
    capability_group="timer",
    capability_label="家用计时器",
    capability_summary="启动、暂停、继续、查询或取消厨房和家庭计时器",
)
