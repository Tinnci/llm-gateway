"""Reactive To-Do & shopping list tools integrated with GenUI checklists."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import Context

from .coeffect_registry import CapabilityPlugin
from .genui_tools import async_publish_ui_card

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

TODO_GET_TOOL_NAME = "todo_get_items"
TODO_ADD_TOOL_NAME = "todo_add_item"
TODO_COMPLETE_TOOL_NAME = "todo_complete_item"
TODO_REMOVE_TOOL_NAME = "todo_remove_item"


def resolve_todo_entity_id(hass: HomeAssistant, list_hint: str = "") -> str:
    """Resolve matching todo.* entity by hint or return first active list."""
    states = list(hass.states.async_all("todo"))
    if not states:
        return ""
    hint = str(list_hint or "").strip().casefold()
    if hint:
        if hint.startswith("todo.") and hass.states.get(hint) is not None:
            return hint
        for st in states:
            name = str(st.attributes.get("friendly_name") or st.entity_id).casefold()
            if hint in name or hint in st.entity_id.casefold():
                return st.entity_id
        # Specific intent prefixes must win over generic "清单".
        if any(w in hint for w in ("待办", "任务", "todo", "to-do")):
            for st in states:
                name = str(st.attributes.get("friendly_name") or "").casefold()
                obj_id = st.entity_id.partition(".")[2].casefold()
                if any(w in name or w in obj_id for w in ("待办", "dai_ban", "todo", "task")):
                    return st.entity_id
        if any(w in hint for w in ("购物", "买", "菜", "shopping")):
            for st in states:
                name = str(st.attributes.get("friendly_name") or "").casefold()
                obj_id = st.entity_id.partition(".")[2].casefold()
                if any(w in name or w in obj_id for w in ("购物", "gou_wu", "shopping")):
                    return st.entity_id
        if "清单" in hint:
            for st in states:
                name = str(st.attributes.get("friendly_name") or "").casefold()
                obj_id = st.entity_id.partition(".")[2].casefold()
                if any(w in name or w in obj_id for w in ("待办", "dai_ban", "todo", "task")):
                    return st.entity_id
    return states[0].entity_id


async def async_fetch_todo_items(
    hass: HomeAssistant, entity_id: str, *, status: str | None = None
) -> list[dict[str, Any]]:
    """Query items via HA todo.get_items response service."""
    data: dict[str, Any] = {"entity_id": entity_id}
    norm_status = str(status or "").strip()
    if norm_status in {"needs_action", "completed"}:
        data["status"] = norm_status
    resp = await hass.services.async_call(
        "todo",
        "get_items",
        data,
        blocking=True,
        context=Context(),
        return_response=True,
    )
    if not isinstance(resp, dict):
        return []
    bucket = resp.get(entity_id) or {}
    items = bucket.get("items") or []
    return [dict(item) for item in items if isinstance(item, dict)]


async def async_publish_todo_card(
    hass: HomeAssistant,
    entity_id: str,
    *,
    items: list[dict[str, Any]],
    subtitle: str = "",
) -> None:
    """Push an interactive GenUI checklist card for a To-Do entity."""
    state = hass.states.get(entity_id)
    title = str((state.attributes.get("friendly_name") if state else "") or "待办清单")
    checklist_items = [
        {
            "uid": str(item.get("uid") or item.get("summary") or idx),
            "summary": str(item.get("summary") or ""),
            "status": str(item.get("status") or "needs_action"),
            "due": str(item.get("due") or ""),
        }
        for idx, item in enumerate(items[:8])
        if item.get("summary")
    ]
    await async_publish_ui_card(
        hass,
        {
            "title": title,
            "subtitle": subtitle or f"{len([i for i in checklist_items if i['status'] == 'needs_action'])} 项未完成",
            "ttl_s": 45,
            "blocks": [{"type": "checklist", "entity_id": entity_id, "items": checklist_items}],
            "bindings": [{"entity_id": entity_id, "domain": "todo", "label": title}],
            "actions": [
                {"label": "关闭"}  # Honest-UI: no action -> disabled unless actionable
            ],
        },
    )


def _todo_specs(name: str, hass: HomeAssistant | None) -> list[dict[str, Any]]:
    if hass is None:
        return []
    if name == TODO_GET_TOOL_NAME:
        return [
            {
                "type": "function",
                "function": {
                    "name": TODO_GET_TOOL_NAME,
                    "description": "Read active items from a Home Assistant To-Do / shopping list and update the checklist display.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "list_name": {"type": "string", "description": "Optional list name or entity_id (e.g. '待办事项', '购物清单')."},
                            "status": {"type": "string", "enum": ["needs_action", "completed"], "description": "Optional status filter."},
                        },
                        "required": [],
                    },
                },
            }
        ]
    if name == TODO_ADD_TOOL_NAME:
        return [
            {
                "type": "function",
                "function": {
                    "name": TODO_ADD_TOOL_NAME,
                    "description": "Add one item to a Home Assistant To-Do or shopping list with optional due date/time.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "item": {"type": "string", "description": "Item summary text."},
                            "list_name": {"type": "string", "description": "Optional list name or entity_id."},
                            "due_date": {"type": "string", "description": "Optional YYYY-MM-DD."},
                            "due_datetime": {"type": "string", "description": "Optional YYYY-MM-DD HH:MM:SS or ISO string."},
                            "description": {"type": "string", "description": "Optional notes."},
                        },
                        "required": ["item"],
                    },
                },
            }
        ]
    if name == TODO_COMPLETE_TOOL_NAME:
        return [
            {
                "type": "function",
                "function": {
                    "name": TODO_COMPLETE_TOOL_NAME,
                    "description": "Mark a To-Do item completed.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "item": {"type": "string", "description": "Item summary or substring."},
                            "list_name": {"type": "string", "description": "Optional list name or entity_id."},
                        },
                        "required": ["item"],
                    },
                },
            }
        ]
    if name == TODO_REMOVE_TOOL_NAME:
        return [
            {
                "type": "function",
                "function": {
                    "name": TODO_REMOVE_TOOL_NAME,
                    "description": "Remove an item from a To-Do list.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "item": {"type": "string", "description": "Item summary or substring."},
                            "list_name": {"type": "string", "description": "Optional list name or entity_id."},
                        },
                        "required": ["item"],
                    },
                },
            }
        ]
    return []


async def _exec_todo_get(hass: HomeAssistant, _opts: dict[str, Any], call: Any) -> dict[str, Any]:
    args = dict(getattr(call, "tool_args", None) or {})
    eid = resolve_todo_entity_id(hass, str(args.get("list_name") or ""))
    if not eid:
        return {"error": "no_todo_list"}
    items = await async_fetch_todo_items(hass, eid, status=args.get("status"))
    await async_publish_todo_card(hass, eid, items=items)
    return {"ok": True, "entity_id": eid, "items": items}


async def _exec_todo_add(hass: HomeAssistant, _opts: dict[str, Any], call: Any) -> dict[str, Any]:
    args = dict(getattr(call, "tool_args", None) or {})
    item = str(args.get("item") or "").strip()
    if not item:
        return {"error": "item_required"}
    eid = resolve_todo_entity_id(hass, str(args.get("list_name") or item))
    if not eid:
        return {"error": "no_todo_list"}
    data: dict[str, Any] = {"entity_id": eid, "item": item}
    for opt in ("due_date", "due_datetime", "description"):
        if args.get(opt):
            data[opt] = str(args[opt])
    await hass.services.async_call("todo", "add_item", data, blocking=True, context=Context())
    items = await async_fetch_todo_items(hass, eid, status="needs_action")
    await async_publish_todo_card(hass, eid, items=items, subtitle=f"已添加：{item}")
    return {"ok": True, "entity_id": eid, "added": item, "items": items}


async def _exec_todo_update(
    hass: HomeAssistant, _opts: dict[str, Any], call: Any, *, remove: bool = False
) -> dict[str, Any]:
    args = dict(getattr(call, "tool_args", None) or {})
    target = str(args.get("item") or "").strip()
    if not target:
        return {"error": "item_required"}
    eid = resolve_todo_entity_id(hass, str(args.get("list_name") or ""))
    if not eid:
        return {"error": "no_todo_list"}
    items = await async_fetch_todo_items(hass, eid)
    matched = next(
        (i for i in items if target.casefold() in str(i.get("summary") or "").casefold()),
        None,
    )
    item_key = str((matched or {}).get("uid") or target)
    if remove:
        await hass.services.async_call(
            "todo", "remove_item", {"entity_id": eid, "item": item_key}, blocking=True, context=Context()
        )
    else:
        await hass.services.async_call(
            "todo",
            "update_item",
            {"entity_id": eid, "item": item_key, "status": "completed"},
            blocking=True,
            context=Context(),
        )
    remaining = await async_fetch_todo_items(hass, eid, status="needs_action")
    await async_publish_todo_card(hass, eid, items=remaining)
    return {"ok": True, "entity_id": eid, "item": (matched or {}).get("summary", target), "items": remaining}


TODO_PLUGINS: tuple[CapabilityPlugin, ...] = (
    CapabilityPlugin(
        name=TODO_GET_TOOL_NAME,
        spoken_hint="我查一下清单。",
        required_domains=("todo",),
        required_services=(("todo", "get_items"),),
        allowed_task_families=("list_management", "home_state", "home_control"),
        build_specs=lambda hass: _todo_specs(TODO_GET_TOOL_NAME, hass),
        execute=_exec_todo_get,
        capability_group="todo",
        capability_label="待办与购物清单",
        capability_summary="查看、新建、勾选完成或删除待办与购物清单条目",
    ),
    CapabilityPlugin(
        name=TODO_ADD_TOOL_NAME,
        spoken_hint="我记到清单里。",
        required_domains=("todo",),
        required_services=(("todo", "add_item"),),
        allowed_task_families=("list_management", "home_control"),
        build_specs=lambda hass: _todo_specs(TODO_ADD_TOOL_NAME, hass),
        execute=_exec_todo_add,
        capability_group="todo",
        capability_label="待办与购物清单",
        capability_summary="查看、新建、勾选完成或删除待办与购物清单条目",
    ),
    CapabilityPlugin(
        name=TODO_COMPLETE_TOOL_NAME,
        spoken_hint="我标记完成。",
        required_domains=("todo",),
        required_services=(("todo", "update_item"),),
        allowed_task_families=("list_management", "home_control"),
        build_specs=lambda hass: _todo_specs(TODO_COMPLETE_TOOL_NAME, hass),
        execute=lambda h, o, c: _exec_todo_update(h, o, c, remove=False),
        capability_group="todo",
        capability_label="待办与购物清单",
        capability_summary="查看、新建、勾选完成或删除待办与购物清单条目",
    ),
    CapabilityPlugin(
        name=TODO_REMOVE_TOOL_NAME,
        spoken_hint="我清理清单项。",
        required_domains=("todo",),
        required_services=(("todo", "remove_item"),),
        allowed_task_families=("list_management", "home_control"),
        build_specs=lambda hass: _todo_specs(TODO_REMOVE_TOOL_NAME, hass),
        execute=lambda h, o, c: _exec_todo_update(h, o, c, remove=True),
        capability_group="todo",
        capability_label="待办与购物清单",
        capability_summary="查看、新建、勾选完成或删除待办与购物清单条目",
    ),
)
