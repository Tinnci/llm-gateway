"""Household local fast-path parsers & executors (todo, timer, intercom, modes, privacy)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import Context
from homeassistant.helpers import area_registry as ar

from .const import DOMAIN
from .genui_tools import KUKUI_AGENT_URL
from .household_mode import HouseholdModeManager
from .intercom_tools import async_broadcast_announcement
from .timer_tools import (
    async_publish_timer_card,
    compute_timer_remaining_seconds,
    format_hhmmss,
    format_timer_remaining_zh,
    resolve_timer_entity_id,
    resolve_timer_entity_ids,
)
from .todo_tools import async_fetch_todo_items, async_publish_todo_card, resolve_todo_entity_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

_FORGET_RE = re.compile(r"(忘掉刚才那句|忘记刚才说的|清除刚才的记录|忘掉上一句|别记刚才那句)")
_CLEAR_HISTORY_RE = re.compile(
    r"(?:清除|清空|删除|重置)(?:所有|全部)?(?:对话|聊天|会话)?(?:历史|记录|上下文)"
    r"|(?:clear|reset|wipe)\s+(?:all\s+)?(?:the\s+)?(?:conversation|chat)\s+history",
    re.IGNORECASE,
)
_GO_HOME_RE = re.compile(
    r"(?:回到|返回|切回|切换到)(?:主界面|主页|主屏|桌面|首页)"
    r"|(?:关闭|隐藏|退出)(?:语音)?(?:界面|弹窗|窗口)"
    r"|(?:go|return|back)\s+(?:to\s+)?(?:the\s+)?(?:home(?:\s+screen)?|dashboard)",
    re.IGNORECASE,
)
_TIMER_START_RE = re.compile(
    r"(?:定一个|设一个|设置一个|定|设|开启|倒计时)?\s*"
    r"(\d+(?:\.\d+)?|半|一|两|二|三|五|十|十五|二十分)\s*(小时|个小时|分钟|分|秒)"
    r".{0,8}(?:计时器|倒计时|闹钟)"
)
_TIMER_CMD_RE = re.compile(r"(计时器|倒计时)")
_INTERCOM_RE = re.compile(r"^(?:请)?(?:帮我)?(?:全屋)?(?:向|给|对)?(客厅|卧室|卧室\s*2|厨房|阳台)?(?:广播|喊话|传话|通知一声|告诉.+?(?=：|:|\s|,|，|$))[:：\s,]*(.+)$")
_MODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("quiet", re.compile(r"(进入|开启|打开|切换到?)(?:家庭)?(安静模式|静音模式|轻声模式)")),
    ("movie", re.compile(r"(进入|开启|打开|切换到?)(?:家庭)?(观影模式|电影模式|看电影模式)")),
    ("guest", re.compile(r"(进入|开启|打开|切换到?)(?:家庭)?(客人模式|访客模式)")),
    ("away", re.compile(r"(我出门了|全家出门了|进入离家模式|开启离家模式)")),
    ("sleep", re.compile(r"(进入家庭睡眠模式|开启全屋睡眠模式)")),
    ("awake", re.compile(r"(退出(?:安静|观影|电影|客人|访客|离家|睡眠)模式|恢复正常模式|我回来了|早安|起床模式)")),
)
_TODO_READ_RE = re.compile(
    r"(?:(?:看看|查看|检查|读一下)\s*(?:现在|当前|目前|今天|明天|本周|我的|这个|一下|所有|全部|里面){0,2}\s*的?\s*(?:待办|购物清单|清单|备忘))"
    r"|(?:(?:待办|购物清单|清单|备忘)(?:列表)?(?:里|上|中)?\s*(?:有哪些|有什么))",
    re.IGNORECASE,
)
_TODO_CAPABILITY_GUARD_RE = re.compile(r"(?:哪些操作|什么操作|怎么用|能做什么|支持什么|有哪些功能)|^(?:你|请问)?(?:能|可以|能够|支持).{0,8}(?:吗|嘛|\?|？)$")
_TODO_COMPLEX_QUERY_RE = re.compile(r"(?:顺序|排序|优先级|整理|分类|统计)")
_TODO_ADD_RE = re.compile(
    r"(?:(?:编辑|修改|更新)?(?:这个|我的)?(?P<list5>待办事项|待办清单|待办|购物清单|清单)(?:列表)?[，,\s]*(?:里|中|上)?(?:帮我)?(?:添加|新增|新建|加上|加|记|写)(?:一个|一条|一项)?\s*(?P<item5>.+))"
    r"|(?:(?:请)?(?:帮我)?(?:添加|新增|新建|加|记)(?:一个|一条|一项)\s*(?P<item6>.+?)(?:这个|这条|这项)?(?P<list6>待办事项|待办清单|待办|购物清单|清单))"
    r"|(?:(?:把|将|在|给)?(?P<list1>待办事项|待办清单|待办|购物清单|清单)(?:里|上|中)?(?:加一个|添加|加上|记一个|记一下|写上)\s*(?P<item1>.+))"
    r"|(?:(?:把|将)(?P<item2>.+?)(?:加到|加入|添加到|写进|放到)(?P<list2>待办事项|待办清单|待办|购物清单|清单))"
    r"|(?:提醒我买(?P<item3>.+))"
    r"|(?:(?:请)?(?:帮我)?(?:新建|创建|新增|添加|加|记|写)(?:一个|一条|一项)?(?P<list4>待办事项|待办清单|待办|购物清单|清单|任务)[，,:：\s]*(?:就是|内容是|内容为|叫|为|是)?(?:需要)?\s*(?P<item4>.+))"
    r"|(?:(?:add|put)\s+(?P<item7>.+?)\s+(?:to|into|onto)\s+(?:my\s+|the\s+)?(?P<list7>to-?do|shopping)\s*(?:list)?)",
    re.IGNORECASE,
)
_TODO_TRAILING_FILLER_RE = re.compile(
    r"(?:(?:到|进)?(?:这个|这条|这项)?(?:待办事项|待办清单|待办|购物清单|清单|任务)(?:列表)?|[，。,.！\s])+$"
)


def _is_english_text(text: str) -> bool:
    s = str(text or "")
    latin = sum(1 for ch in s if ("a" <= ch <= "z") or ("A" <= ch <= "Z"))
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    return latin >= 2 and (cjk == 0 or latin >= cjk * 4)
_TODO_DONE_RE = re.compile(
    r"(?:把|将)(?P<item1>.+?)(?:标记完成|已完成|标为完成|买好了|搞定了)"
    r"|(?:从?(?P<list2>待办|购物清单|清单)(?:里|中)?(?:删除|去掉|划掉)(?P<item2>.+))"
)
_CN_NUMS = {"半": 0.5, "一": 1.0, "两": 2.0, "二": 2.0, "三": 3.0, "五": 5.0, "十": 10.0, "十五": 15.0, "二十分": 20.0}


def parse_household_candidate(
    text: str,
    normalized: str,
    candidate_factory: Callable[..., Any],
) -> Any | None:
    """Return a LocalActionCandidate for family-life fast paths, or None."""
    raw = str(text or "").strip().replace("代办", "待办")
    norm = str(normalized or "").replace("代办", "待办")
    if not raw or not norm:
        return None

    if _FORGET_RE.search(normalized):
        return candidate_factory(
            family="home_control",
            action="privacy_forget_last",
            target_hint=raw,
            confidence=0.96,
        )

    if _CLEAR_HISTORY_RE.search(raw):
        return candidate_factory(
            family="home_control",
            action="privacy_clear_history",
            target_hint=raw,
            confidence=0.96,
        )

    if _GO_HOME_RE.search(raw):
        return candidate_factory(
            family="home_control",
            action="ui_go_home",
            target_hint=raw,
            confidence=0.95,
        )

    for mode_name, pat in _MODE_PATTERNS:
        if pat.search(normalized):
            return candidate_factory(
                family="household_mode",
                action="household_mode_set",
                target_hint=raw,
                option=mode_name,
                confidence=0.92,
            )

    if m := _INTERCOM_RE.search(raw):
        area = str(m.group(1) or "").strip()
        msg = str(m.group(2) or "").strip()
        if msg:
            return candidate_factory(
                family="intercom",
                action="intercom_broadcast",
                area=area,
                target_hint=msg,
                confidence=0.9,
            )

    if m := _TIMER_START_RE.search(raw):
        num_tok, unit = m.group(1), m.group(2)
        val = _CN_NUMS.get(num_tok)
        if val is None:
            try:
                val = float(num_tok)
            except ValueError:
                val = None
        if val is not None and val > 0:
            mult = 3600 if "小时" in unit else 60 if "分" in unit else 1
            secs = max(1, round(val * mult))
            return candidate_factory(
                family="timer_control",
                action="timer_start",
                domain="timer",
                target_hint=raw,
                target_temperature=float(secs),
                confidence=0.93,
            )

    if _TIMER_CMD_RE.search(norm):
        if any(w in norm for w in ("取消", "停止", "关掉", "清除")):
            return candidate_factory(
                family="timer_control", action="timer_cancel", domain="timer", target_hint=raw, confidence=0.91
            )
        if "暂停" in norm:
            return candidate_factory(
                family="timer_control", action="timer_pause", domain="timer", target_hint=raw, confidence=0.91
            )
        if any(w in norm for w in ("继续", "恢复")):
            return candidate_factory(
                family="timer_control", action="timer_resume", domain="timer", target_hint=raw, confidence=0.91
            )
        if any(
            w in norm
            for w in ("还剩", "多久", "状态", "看看", "几点", "检查", "有没有", "活跃", "运行", "正在", "查看", "查询")
        ):
            return candidate_factory(
                family="timer_control", action="timer_status", domain="timer", target_hint=raw, confidence=0.9
            )

    if _TODO_CAPABILITY_GUARD_RE.search(raw):
        return None

    if m := _TODO_DONE_RE.search(raw):
        item = (m.group("item1") or m.group("item2") or "").strip(" ，。,.！")
        if item:
            return candidate_factory(
                family="list_management",
                action="todo_complete",
                domain="todo",
                target_hint=item,
                option="remove" if m.group("item2") else "complete",
                confidence=0.91,
            )

    if m := _TODO_ADD_RE.search(raw):
        item = (
            m.group("item1")
            or m.group("item2")
            or m.group("item3")
            or m.group("item4")
            or m.group("item5")
            or m.group("item6")
            or m.group("item7")
            or ""
        ).strip(" ，。,.！")
        for prefix in ("就是", "内容是", "内容为", "一个", "一条", "一项"):
            if item.startswith(prefix):
                item = item[len(prefix) :].strip(" ：:，。,.！")
        item = _TODO_TRAILING_FILLER_RE.sub("", item).strip(" ：:，。,.！")
        list_hint = (
            m.group("list1")
            or m.group("list2")
            or m.group("list4")
            or m.group("list5")
            or m.group("list6")
            or m.group("list7")
            or ("购物清单" if m.group("item3") else "")
        ).strip()
        if item:
            return candidate_factory(
                family="list_management",
                action="todo_add",
                domain="todo",
                target_hint=item,
                option=list_hint,
                confidence=0.92,
            )

    if _TODO_READ_RE.search(raw) and not _TODO_COMPLEX_QUERY_RE.search(raw):
        return candidate_factory(
            family="list_management", action="todo_list", domain="todo", target_hint=raw, confidence=0.9
        )

    return None


async def async_execute_household_candidate(
    hass: HomeAssistant,
    candidate: Any,
    result_factory: Callable[..., Any],
) -> Any:
    """Execute one household fast-path candidate."""
    action = candidate.action
    runtime = _find_runtime(hass)

    if action == "privacy_forget_last":
        conv_id = candidate.option or None
        if runtime is not None:
            if getattr(runtime, "memory", None) is not None:
                await runtime.memory.async_forget_last_turn(conv_id)
            if getattr(runtime, "trace_store", None) is not None and callable(
                getattr(runtime.trace_store, "async_forget_last", None)
            ):
                await runtime.trace_store.async_forget_last(conv_id)
            sess = getattr(runtime, "session", None)
            if sess is not None and callable(getattr(sess, "post", None)):
                try:
                    async with sess.post(f"{KUKUI_AGENT_URL}/api/v1/eval/traces/forget-last", timeout=0.6):
                        pass
                except Exception:  # noqa: BLE001
                    pass
        return result_factory(
            "executed",
            "好的，已经忘掉刚才那句对话。",
            candidate=candidate,
            action_trace={"control_scope": "privacy_forget_last"},
        )

    if action == "privacy_clear_history":
        conv_id = candidate.option or None
        cleared_sessions = 0
        if runtime is not None and getattr(runtime, "memory", None) is not None:
            clear_fn = getattr(runtime.memory, "async_clear_session", None)
            if callable(clear_fn):
                cleared_sessions = int(await clear_fn(conv_id, clear_all=True))
        speech = (
            "Conversation history cleared."
            if _is_english_text(candidate.target_hint)
            else "已清除对话历史。"
        )
        return result_factory(
            "executed",
            speech,
            candidate=candidate,
            action_trace={
                "control_scope": "privacy_clear_history",
                "cleared_sessions": cleared_sessions,
            },
        )

    if action == "ui_go_home":
        if runtime is not None:
            sess = getattr(runtime, "session", None)
            if sess is not None and callable(getattr(sess, "post", None)):
                sent = False
                for suffix in ("/api/v1/ui/home", "/api/v1/ui/card/dismiss"):
                    try:
                        async with sess.post(f"{KUKUI_AGENT_URL}{suffix}", timeout=0.8) as resp:
                            if getattr(resp, "status", 500) < 400:
                                sent = True
                                break
                    except Exception:  # noqa: BLE001
                        continue
                _ = sent
        speech = (
            "Returned to the home screen."
            if _is_english_text(candidate.target_hint)
            else "已返回主界面。"
        )
        return result_factory(
            "executed",
            speech,
            candidate=candidate,
            action_trace={"control_scope": "ui_go_home"},
        )

    if action == "household_mode_set":
        if runtime is None:
            return result_factory("error", "家庭模式管理器当前未就绪。", candidate=candidate, reason="runtime_missing")
        mgr = getattr(runtime, "household_mode", None)
        if mgr is None:
            mgr = HouseholdModeManager(hass, runtime)
            runtime.household_mode = mgr
        res = await mgr.async_set_mode(candidate.option or "awake", area_id=candidate.default_area_id)
        if not res.get("ok"):
            return result_factory("error", "切换家庭模式失败。", candidate=candidate, reason=str(res.get("error") or ""))
        labels = {
            "awake": "已恢复正常家庭模式。",
            "quiet": "已进入安静模式，语音音量已调轻。",
            "sleep": "已进入家庭睡眠模式，祝你晚安。",
            "movie": "已进入观影模式，语音音量已调轻。",
            "away": "一路平安，已进入离家模式。",
            "guest": "已开启客人模式，私人记忆将保持隐藏。",
        }
        return result_factory(
            "executed",
            labels.get(candidate.option, f"已切换到{candidate.option}模式。"),
            candidate=candidate,
            action_trace={"control_scope": "household_mode", "mode": candidate.option, "applied": res.get("applied", [])},
        )

    if action == "intercom_broadcast":
        res = await async_broadcast_announcement(hass, candidate.target_hint, target_area=candidate.area)
        if not res.get("ok"):
            return result_factory("error", "没有找到可用的广播设备。", candidate=candidate, reason="no_intercom_target")
        return result_factory(
            "executed",
            f"已广播：{candidate.target_hint}",
            candidate=candidate,
            action_trace={"control_scope": "intercom_broadcast", "targets": res.get("targets", [])},
        )

    if action.startswith("timer_"):
        return await _exec_timer_fast_path(hass, candidate, result_factory)

    if action.startswith("todo_"):
        return await _exec_todo_fast_path(hass, candidate, result_factory)

    return None


async def _exec_timer_fast_path(
    hass: HomeAssistant, candidate: Any, result_factory: Callable[..., Any]
) -> Any:
    hint = str(candidate.target_hint or "")
    prefer_active = candidate.action in {"timer_cancel", "timer_pause", "timer_resume", "timer_status"}
    match_all = candidate.action == "timer_cancel" and any(w in hint for w in ("所有", "全部"))
    if match_all:
        eids = resolve_timer_entity_ids(hass, hint, prefer_active=True, match_all=True)
        if not eids:
            await async_publish_timer_card(hass)
            return result_factory(
                "executed",
                "目前没有正在运行的计时器。",
                candidate=candidate,
                action_trace={"control_scope": "timer_control", "cancelled": []},
            )
    else:
        eid = resolve_timer_entity_id(hass, hint, prefer_active=prefer_active)
        if not eid:
            return result_factory(
                "error",
                "家里还没有配置计时器实体，请在 Home Assistant 中添加计时器。",
                candidate=candidate,
                reason="timer_missing",
            )
        eids = [eid]

    eid = eids[0]
    ctx = Context()
    if candidate.action == "timer_start":
        secs = max(1, int(candidate.target_temperature or 300))
        await hass.services.async_call(
            "timer", "start", {"entity_id": eid, "duration": format_hhmmss(secs)}, blocking=True, context=ctx
        )
        await async_publish_timer_card(hass)
        dur_label = f"{secs // 60}分钟" if secs % 60 == 0 else f"{secs}秒"
        return result_factory(
            "executed",
            f"已开始{dur_label}计时。",
            candidate=candidate,
            action_trace={"control_scope": "timer_control", "entity_id": eid, "seconds": secs},
        )
    if candidate.action == "timer_cancel":
        for target_eid in eids:
            await hass.services.async_call("timer", "cancel", {"entity_id": target_eid}, blocking=True, context=ctx)
        await async_publish_timer_card(hass)
        speech = "已取消所有计时器。" if (match_all or len(eids) > 1) else "已取消计时器。"
        return result_factory(
            "executed",
            speech,
            candidate=candidate,
            action_trace={"control_scope": "timer_control", "entity_ids": eids},
        )
    if candidate.action == "timer_pause":
        await hass.services.async_call("timer", "pause", {"entity_id": eid}, blocking=True, context=ctx)
        await async_publish_timer_card(hass)
        return result_factory("executed", "已暂停计时器。", candidate=candidate, action_trace={"control_scope": "timer_control", "entity_id": eid})
    if candidate.action == "timer_resume":
        await hass.services.async_call("timer", "start", {"entity_id": eid}, blocking=True, context=ctx)
        await async_publish_timer_card(hass)
        return result_factory("executed", "已继续计时器。", candidate=candidate, action_trace={"control_scope": "timer_control", "entity_id": eid})

    await async_publish_timer_card(hass)
    named_hint = any(w in hint for w in ("厨房", "家庭", "kitchen", "household"))
    states_to_check = (
        [st]
        if named_hint and (st := hass.states.get(eid)) is not None
        else list(hass.states.async_all("timer"))
    )
    active_parts: list[str] = []
    for st in states_to_check:
        if st.state in {"active", "paused"}:
            name = str(st.attributes.get("friendly_name") or st.entity_id)
            rem_zh = format_timer_remaining_zh(compute_timer_remaining_seconds(st))
            state_zh = "正在运行" if st.state == "active" else "已暂停"
            active_parts.append(f"{name}{state_zh}，还剩{rem_zh}")
    speech = "，".join(active_parts) + "。" if active_parts else "目前没有活跃的计时器。"
    return result_factory("executed", speech, candidate=candidate, action_trace={"control_scope": "timer_status", "entity_ids": [s.entity_id for s in states_to_check]})


async def _exec_todo_fast_path(
    hass: HomeAssistant, candidate: Any, result_factory: Callable[..., Any]
) -> Any:
    if not hass.services.has_service("todo", "get_items"):
        return result_factory(
            "error",
            "还没有开启待办事项列表，请先在 Home Assistant 添加本地待办集成。",
            candidate=candidate,
            reason="todo_unconfigured",
        )
    eid = resolve_todo_entity_id(hass, candidate.option or candidate.target_hint)
    if not eid:
        return result_factory("error", "没有找到可用的待办清单。", candidate=candidate, reason="todo_entity_missing")
    list_title = str((hass.states.get(eid).attributes.get("friendly_name") if hass.states.get(eid) else "") or "待办清单")
    ctx = Context()

    if candidate.action == "todo_add":
        await hass.services.async_call(
            "todo", "add_item", {"entity_id": eid, "item": candidate.target_hint}, blocking=True, context=ctx
        )
        items = await async_fetch_todo_items(hass, eid, status="needs_action")
        await async_publish_todo_card(hass, eid, items=items, subtitle=f"已添加：{candidate.target_hint}")
        speech = (
            f'Added "{candidate.target_hint}" to your {list_title}.'
            if _is_english_text(candidate.target_hint) or str(candidate.option or "").lower().startswith(("to", "shop"))
            else f"已把“{candidate.target_hint}”加入{list_title}。"
        )
        return result_factory(
            "executed",
            speech,
            candidate=candidate,
            action_trace={"control_scope": "todo_add", "entity_id": eid, "item": candidate.target_hint},
        )

    if candidate.action == "todo_complete":
        items = await async_fetch_todo_items(hass, eid)
        matched = next(
            (i for i in items if candidate.target_hint.casefold() in str(i.get("summary") or "").casefold()),
            None,
        )
        key = str((matched or {}).get("uid") or candidate.target_hint)
        svc = "remove_item" if candidate.option == "remove" else "update_item"
        data = {"entity_id": eid, "item": key}
        if svc == "update_item":
            data["status"] = "completed"
        await hass.services.async_call("todo", svc, data, blocking=True, context=ctx)
        rem = await async_fetch_todo_items(hass, eid, status="needs_action")
        await async_publish_todo_card(hass, eid, items=rem)
        verb = "删除" if svc == "remove_item" else "标记完成"
        return result_factory(
            "executed",
            f"已从{list_title}{verb}“{(matched or {}).get('summary', candidate.target_hint)}”。",
            candidate=candidate,
            action_trace={"control_scope": f"todo_{candidate.option or 'complete'}", "entity_id": eid},
        )

    items = await async_fetch_todo_items(hass, eid, status="needs_action")
    await async_publish_todo_card(hass, eid, items=items)
    if not items:
        speech = f"{list_title}目前是空的。"
    else:
        top = "、".join(str(i.get("summary")) for i in items[:4])
        more = f"等共{len(items)}项" if len(items) > 4 else ""
        speech = f"{list_title}里有：{top}{more}。"
    return result_factory("executed", speech, candidate=candidate, action_trace={"control_scope": "todo_list", "entity_id": eid})


def _find_runtime(hass: HomeAssistant) -> Any:
    cfg_entries = getattr(hass, "config_entries", None)
    if cfg_entries is not None and callable(getattr(cfg_entries, "async_entries", None)):
        for entry in cfg_entries.async_entries(DOMAIN):
            rd = getattr(entry, "runtime_data", None)
            if rd is not None and hasattr(rd, "turn_controller"):
                return rd
    data = getattr(hass, "data", None)
    if isinstance(data, dict):
        bucket = data.get(DOMAIN)
        if isinstance(bucket, dict):
            for val in bucket.values():
                if hasattr(val, "turn_controller"):
                    return val
    return None
