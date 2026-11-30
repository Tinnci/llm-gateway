"""Dual-surface GenUI declarative card validator, publisher, and OpenAI tool."""

from __future__ import annotations

from copy import deepcopy
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

GENUI_TOOL_NAME = "render_ui_card"
KUKUI_AGENT_URL = (os.environ.get("KUKUI_AGENT_URL") or "http://127.0.0.1:10710").rstrip("/")
UI_CARD_EVENT = "llm_gateway_ui_card"
_ALLOWED_BLOCKS = frozenset({"stat_row", "checklist", "keyvalue", "timeline", "table", "callout"})


def sanitize_ui_card(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and bound a declarative GenUI card payload."""
    title = str(payload.get("title") or "").strip()[:80]
    subtitle = str(payload.get("subtitle") or "").strip()[:120]
    raw_blocks = payload.get("blocks") or []
    raw_actions = payload.get("actions") or []
    if not title and not raw_blocks:
        return None

    blocks: list[dict[str, Any]] = []
    if isinstance(raw_blocks, list):
        for blk in raw_blocks[:6]:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "").strip()
            if btype not in _ALLOWED_BLOCKS:
                continue
            blocks.append(deepcopy(blk))

    actions: list[dict[str, Any]] = []
    if isinstance(raw_actions, list):
        for act in raw_actions[:4]:
            if not isinstance(act, dict):
                continue
            label = str(act.get("label") or "").strip()[:24]
            if not label:
                continue
            item: dict[str, Any] = {"label": label}
            if isinstance(act.get("action"), dict):
                item["action"] = deepcopy(act["action"])
            actions.append(item)

    try:
        ttl_s = int(payload.get("ttl_s", 45))
    except (TypeError, ValueError):
        ttl_s = 45
    ttl_s = max(5, min(300, ttl_s))

    raw_bindings = payload.get("bindings") or []
    bindings: list[dict[str, str]] = []
    if isinstance(raw_bindings, list):
        for bind in raw_bindings[:6]:
            if not isinstance(bind, dict):
                continue
            eid = str(bind.get("entity_id") or "").strip()
            if not eid:
                continue
            cleaned_bind: dict[str, str] = {"entity_id": eid}
            for key in ("domain", "label", "state", "finishes_at", "remaining"):
                val = bind.get(key)
                if val is not None and str(val).strip():
                    cleaned_bind[key] = str(val).strip()[:120]
            bindings.append(cleaned_bind)

    card: dict[str, Any] = {
        "title": title or "智能家庭",
        "subtitle": subtitle,
        "ttl_s": ttl_s,
        "pin": bool(payload.get("pin", False)),
        "blocks": blocks,
        "actions": actions,
    }
    if bindings:
        card["bindings"] = bindings
    return card


async def async_publish_ui_card(
    hass: HomeAssistant | None,
    card_payload: dict[str, Any],
    *,
    session: Any = None,
) -> dict[str, Any]:
    """Validate, fire HA event, and push UI card to kukui-display-agent."""
    card = sanitize_ui_card(card_payload)
    if card is None:
        return {"ok": False, "error": "invalid_ui_card"}
    if hass is not None:
        bus = getattr(hass, "bus", None)
        if bus is not None and callable(getattr(bus, "async_fire", None)):
            bus.async_fire(UI_CARD_EVENT, card)

    pushed = False
    http_session = session
    if http_session is None and hass is not None:
        try:
            from .household_capabilities import _find_runtime

            rt = _find_runtime(hass)
            if rt is not None:
                rt.latest_ui_card = card
            if rt is not None and hasattr(rt, "session"):
                http_session = rt.session
        except Exception:  # noqa: BLE001
            http_session = None
    if http_session is not None and callable(getattr(http_session, "post", None)):
        try:
            async with http_session.post(
                f"{KUKUI_AGENT_URL}/api/v1/ui/card",
                json=card,
                timeout=0.8,
            ) as resp:
                pushed = resp.status < 300
        except Exception:  # noqa: BLE001 - UI push must never block spoken reply
            pushed = False
    return {"ok": True, "card": card, "display_pushed": pushed}


def genui_tool_specs(hass: HomeAssistant | None = None) -> list[dict[str, Any]]:
    """Build OpenAI schema for render_ui_card."""
    if hass is None:
        return []
    return [
        {
            "type": "function",
            "function": {
                "name": GENUI_TOOL_NAME,
                "description": (
                    "Push a rich declarative visual card to the Kukui wall tablet and HA panel while "
                    "keeping the spoken reply concise (1-2 sentences). Ideal for To-Do checklists, "
                    "timers, hourly weather timelines, RoomMind diagnostics, and multi-item comparisons."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short card title."},
                        "subtitle": {"type": "string", "description": "Optional subtitle."},
                        "ttl_s": {"type": "integer", "description": "Display seconds (5-300, default 45)."},
                        "pin": {"type": "boolean", "description": "Pin card until dismissed."},
                        "blocks": {
                            "type": "array",
                            "description": (
                                "UI blocks: stat_row (items:[{label,value,tone?}]), checklist (entity_id,items:[{summary,uid,status}]), "
                                "keyvalue (pairs:[{key,value}]), timeline (items:[{time,title,desc?}]), "
                                "table (headers:[...],rows:[[...]]), callout (text,tone?)."
                            ),
                            "items": {"type": "object"},
                        },
                        "actions": {
                            "type": "array",
                            "description": "Up to 4 action buttons [{label, action:{kind:'ha_service'|'prompt', domain?, service?, data?, text?}}].",
                            "items": {"type": "object"},
                        },
                    },
                    "required": ["title", "blocks"],
                },
            },
        }
    ]


async def async_execute_genui_tool(
    hass: HomeAssistant,
    options: dict[str, Any],
    tool_call: Any,
) -> dict[str, Any]:
    """Execute render_ui_card tool call and attach session if loaded."""
    args = dict(getattr(tool_call, "tool_args", None) or {})
    session = None
    try:
        from .const import DOMAIN

        cfg_entries = getattr(hass, "config_entries", None)
        if cfg_entries is not None and callable(getattr(cfg_entries, "async_entries", None)):
            for entry in cfg_entries.async_entries(DOMAIN):
                rd = getattr(entry, "runtime_data", None)
                if rd is not None and hasattr(rd, "session"):
                    session = rd.session
                    break
    except Exception:  # noqa: BLE001
        session = None
    _ = options
    return await async_publish_ui_card(hass, args, session=session)
