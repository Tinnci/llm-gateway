"""Composable Household Mode overlays with LIFO Revertible Effects."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from homeassistant.core import Context
from homeassistant.helpers.storage import Store

from .coeffect_registry import CapabilityPlugin
from .const import DOMAIN, LOGGER

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

HOUSEHOLD_MODE_TOOL_NAME = "household_mode_set"
VALID_HOUSEHOLD_MODES = ("awake", "quiet", "sleep", "movie", "away", "guest")


def _disposer_from_spec(hass: HomeAssistant, runtime: Any, spec: dict[str, Any]) -> Callable[[], Any] | None:
    kind = spec.get("kind")
    if kind == "guest_mode":
        def _restore_guest() -> None:
            runtime.guest_mode = bool(spec.get("value", False))
        return _restore_guest
    if kind == "service":
        domain = str(spec.get("domain") or "")
        service = str(spec.get("service") or "")
        data = dict(spec.get("data") or {})
        if not domain or not service:
            return None

        async def _restore_service() -> None:
            if hass.services.has_service(domain, service):
                await hass.services.async_call(domain, service, data, blocking=True, context=Context())
        return _restore_service
    return None


class HouseholdModeManager:
    """Manage composable household modes backed by persisted LIFO rollback operations."""

    def __init__(self, hass: HomeAssistant, runtime: Any, *, entry_id: str = "") -> None:
        self._hass = hass
        self._runtime = runtime
        self.current_mode: str = "awake"
        self._active_disposers: list[Callable[[], Any]] = []
        self._disposer_specs: list[dict[str, Any]] = []
        self._store: Store[dict[str, Any]] | None = (
            Store(hass, 1, f"{DOMAIN}.{entry_id}.household_mode")
            if entry_id
            and hass is not None
            and hasattr(hass, "config")
            and callable(getattr(hass.config, "path", None))
            else None
        )

    async def async_load(self) -> None:
        """Restore active household mode and crash-safe rollback specs after restart."""
        if self._store is None:
            return
        data = await self._store.async_load() or {}
        if not isinstance(data, dict):
            return
        mode = str(data.get("current_mode") or "awake")
        if mode in VALID_HOUSEHOLD_MODES:
            self.current_mode = mode
        raw_specs = data.get("disposer_specs") or []
        if isinstance(raw_specs, list):
            for spec in raw_specs:
                if not isinstance(spec, dict):
                    continue
                fn = _disposer_from_spec(self._hass, self._runtime, spec)
                if fn is not None:
                    self._disposer_specs.append(spec)
                    self._active_disposers.append(fn)
            if self.current_mode == "guest":
                self._runtime.guest_mode = True

    async def _async_save(self) -> None:
        if self._store is None:
            return
        await self._store.async_save(
            {
                "current_mode": self.current_mode,
                "disposer_specs": list(self._disposer_specs),
            }
        )

    async def _unwind(self) -> int:
        disposers = list(self._active_disposers)
        self._active_disposers.clear()
        self._disposer_specs.clear()
        ran = 0
        for fn in reversed(disposers):
            try:
                res = fn()
                if inspect.isawaitable(res):
                    await res
                ran += 1
            except Exception:  # noqa: BLE001
                LOGGER.warning("HouseholdMode disposer failed", exc_info=True)
        return ran

    async def async_set_mode(
        self,
        mode: str,
        *,
        area_id: str = "",
    ) -> dict[str, Any]:
        """Unwind prior mode effects in LIFO order, then mount *mode*."""
        target = str(mode or "awake").strip().lower()
        if target not in VALID_HOUSEHOLD_MODES:
            return {"ok": False, "error": f"invalid_mode:{target}"}

        unwound = await self._unwind()
        ctx = Context()
        applied: list[str] = []

        if target in {"quiet", "sleep", "movie"}:
            tts_vol_eid = "input_number.kukui_tts_volume_day"
            prev_st = self._hass.states.get(tts_vol_eid)
            if (
                prev_st is not None
                and self._hass.services.has_service("input_number", "set_value")
            ):
                try:
                    prev_val = float(prev_st.state)
                except (TypeError, ValueError):
                    prev_val = None
                if prev_val is not None and prev_val > 0.55:
                    await self._hass.services.async_call(
                        "input_number",
                        "set_value",
                        {"entity_id": tts_vol_eid, "value": 0.55},
                        blocking=True,
                        context=ctx,
                    )
                    applied.append("tts_quiet")

                    async def _restore_tts(v: float = prev_val) -> None:
                        await self._hass.services.async_call(
                            "input_number",
                            "set_value",
                            {"entity_id": tts_vol_eid, "value": v},
                            blocking=True,
                            context=Context(),
                        )

                    self._disposer_specs.append(
                        {
                            "kind": "service",
                            "domain": "input_number",
                            "service": "set_value",
                            "data": {"entity_id": tts_vol_eid, "value": prev_val},
                        }
                    )
                    self._active_disposers.append(_restore_tts)

        if target == "sleep" and self._hass.services.has_service("roommind", "sleep_action"):
            rm_area = area_id or "wo_shi"
            await self._hass.services.async_call(
                "roommind",
                "sleep_action",
                {"area_id": rm_area, "action": "sleep_now"},
                blocking=True,
                context=ctx,
            )
            applied.append(f"roommind_sleep:{rm_area}")

            async def _clear_sleep(aid: str = rm_area) -> None:
                if self._hass.services.has_service("roommind", "sleep_action"):
                    await self._hass.services.async_call(
                        "roommind",
                        "sleep_action",
                        {"area_id": aid, "action": "clear"},
                        blocking=True,
                        context=Context(),
                    )

            self._disposer_specs.append(
                {
                    "kind": "service",
                    "domain": "roommind",
                    "service": "sleep_action",
                    "data": {"area_id": rm_area, "action": "clear"},
                }
            )
            self._active_disposers.append(_clear_sleep)

        if target == "away":
            if self._hass.services.has_service("roommind", "set_vacation"):
                await self._hass.services.async_call(
                    "roommind",
                    "set_vacation",
                    {"enabled": True},
                    blocking=True,
                    context=ctx,
                )
                applied.append("roommind_vacation")

                async def _clear_vac() -> None:
                    if self._hass.services.has_service("roommind", "set_vacation"):
                        await self._hass.services.async_call(
                            "roommind",
                            "set_vacation",
                            {"enabled": False},
                            blocking=True,
                            context=Context(),
                        )

                self._disposer_specs.append(
                    {
                        "kind": "service",
                        "domain": "roommind",
                        "service": "set_vacation",
                        "data": {"enabled": False},
                    }
                )
                self._active_disposers.append(_clear_vac)

        if target == "guest":
            self._runtime.guest_mode = True
            applied.append("memory_guest_filter")

            def _restore_guest() -> None:
                self._runtime.guest_mode = False

            self._disposer_specs.append({"kind": "guest_mode", "value": False})
            self._active_disposers.append(_restore_guest)

        self.current_mode = target
        await self._async_save()
        return {
            "ok": True,
            "mode": target,
            "unwound": unwound,
            "applied": applied,
        }


def _mode_specs(hass: HomeAssistant | None) -> list[dict[str, Any]]:
    if hass is None:
        return []
    return [
        {
            "type": "function",
            "function": {
                "name": HOUSEHOLD_MODE_TOOL_NAME,
                "description": (
                    "Switch composable household mode (awake/quiet/sleep/movie/away/guest) with automatic "
                    "LIFO rollback of previous mode overlays."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": list(VALID_HOUSEHOLD_MODES)},
                        "area_id": {"type": "string", "description": "Optional room area ID."},
                    },
                    "required": ["mode"],
                },
            },
        }
    ]


async def _exec_mode_tool(hass: HomeAssistant, _opts: dict[str, Any], call: Any) -> dict[str, Any]:
    from .household_capabilities import _find_runtime

    args = dict(getattr(call, "tool_args", None) or {})
    mode = str(args.get("mode") or "awake")
    area_id = str(args.get("area_id") or "")
    runtime = _find_runtime(hass)
    if runtime is None:
        return {"error": "runtime_unavailable"}
    mgr = getattr(runtime, "household_mode", None)
    if mgr is None:
        mgr = HouseholdModeManager(hass, runtime)
        runtime.household_mode = mgr
    return await mgr.async_set_mode(mode, area_id=area_id)


HOUSEHOLD_MODE_PLUGIN = CapabilityPlugin(
    name=HOUSEHOLD_MODE_TOOL_NAME,
    spoken_hint="好的，切换家庭模式。",
    required_domains=(),
    required_services=(),
    allowed_task_families=("home_control", "household_mode"),
    build_specs=_mode_specs,
    execute=_exec_mode_tool,
    capability_group="household_mode",
    capability_label="家庭模式",
    capability_summary="切换安静、睡眠、观影、离家或访客模式并支持自动回滚",
)
