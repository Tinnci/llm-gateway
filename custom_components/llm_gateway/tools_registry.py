"""Single declaration point for gateway-native external tools.

Gateway tools live outside Home Assistant's intent stack: their OpenAI
specs are injected next to the HA tool schema and their execution is
driven by the tool loop itself. Adding one means appending a
:class:`ExternalTool` here — spec source, executor, and the spoken hint
played while it runs — instead of touching three modules.

@module llm_gateway.tools_registry
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .coeffect_registry import CapabilityPlugin
from .genui_tools import GENUI_TOOL_NAME, async_execute_genui_tool, genui_tool_specs
from .household_mode import HOUSEHOLD_MODE_PLUGIN
from .intercom_tools import INTERCOM_PLUGIN
from .roommind_tools import (
    ROOMMIND_CONTROL_TOOL_NAME,
    ROOMMIND_STATUS_TOOL_NAME,
    async_execute_roommind_control_tool,
    async_execute_roommind_status_tool,
    roommind_tool_specs,
)
from .search import (
    SEARCH_TOOL_NAME,
    async_execute_search_tool,
    available_search_tools,
)
from .timer_tools import TIMER_PLUGIN
from .todo_tools import TODO_PLUGINS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import aiohttp
    from homeassistant.core import HomeAssistant


@dataclass(frozen=True, slots=True)
class ExternalTool:
    """A gateway-native tool executed outside Home Assistant."""

    name: str
    spoken_hint: str
    build_specs: Callable[..., list[dict[str, Any]]]
    execute: Callable[..., Awaitable[dict[str, Any]]]
    requires_hass: bool = False
    plugin: CapabilityPlugin | None = None


async def _execute_search(
    session: aiohttp.ClientSession,
    options: dict[str, Any],
    tool_call: Any,  # noqa: ANN401 - llm.ToolInput arrives via the loop
) -> dict[str, Any]:
    return await async_execute_search_tool(session, options, tool_call)


SEARCH_TOOL = ExternalTool(
    name=SEARCH_TOOL_NAME,
    spoken_hint="我查一下。",
    build_specs=available_search_tools,
    execute=_execute_search,
)

ROOMMIND_STATUS_TOOL = ExternalTool(
    name=ROOMMIND_STATUS_TOOL_NAME,
    spoken_hint="我看看温控状态。",
    build_specs=lambda _options, hass=None: roommind_tool_specs(ROOMMIND_STATUS_TOOL_NAME, hass),
    execute=lambda hass, options, call: async_execute_roommind_status_tool(hass, options, call),
    requires_hass=True,
)

ROOMMIND_CONTROL_TOOL = ExternalTool(
    name=ROOMMIND_CONTROL_TOOL_NAME,
    spoken_hint="好的，我来调整温控。",
    build_specs=lambda _options, hass=None: roommind_tool_specs(ROOMMIND_CONTROL_TOOL_NAME, hass),
    execute=lambda hass, options, call: async_execute_roommind_control_tool(hass, options, call),
    requires_hass=True,
)

GENUI_TOOL = ExternalTool(
    name=GENUI_TOOL_NAME,
    spoken_hint="",
    build_specs=lambda _options, hass=None: genui_tool_specs(hass),
    execute=lambda hass, options, call: async_execute_genui_tool(hass, options, call),
    requires_hass=True,
)


def _plugin_to_external_tool(plugin: CapabilityPlugin) -> ExternalTool:
    return ExternalTool(
        name=plugin.name,
        spoken_hint=plugin.spoken_hint,
        build_specs=lambda _options, hass=None, _p=plugin: _p.build_specs(hass) if _p.is_active(hass) else [],
        execute=lambda hass, options, call, _p=plugin: _p.execute(hass, options, call),
        requires_hass=True,
        plugin=plugin,
    )


_COEFFECT_TOOLS: tuple[ExternalTool, ...] = (
    *(_plugin_to_external_tool(plugin) for plugin in TODO_PLUGINS),
    _plugin_to_external_tool(TIMER_PLUGIN),
    _plugin_to_external_tool(INTERCOM_PLUGIN),
    _plugin_to_external_tool(HOUSEHOLD_MODE_PLUGIN),
)

_EXTERNAL_TOOLS: tuple[ExternalTool, ...] = (
    SEARCH_TOOL,
    ROOMMIND_STATUS_TOOL,
    ROOMMIND_CONTROL_TOOL,
    GENUI_TOOL,
    *_COEFFECT_TOOLS,
)


def enabled_external_tools(
    options: dict[str, Any],
    hass: HomeAssistant | None = None,
) -> tuple[ExternalTool, ...]:
    """Return declarations whose providers or runtime coeffects are active."""
    enabled: list[ExternalTool] = []
    for tool in _EXTERNAL_TOOLS:
        if getattr(tool, "requires_hass", False):
            if hass is None:
                continue
            plugin = getattr(tool, "plugin", None)
            if plugin is not None and not plugin.is_active(hass):
                continue
            if tool.build_specs(options, hass=hass):
                enabled.append(tool)
        elif tool.build_specs(options):
            enabled.append(tool)
    return tuple(enabled)


def build_external_tool_specs(
    declaration: ExternalTool,
    options: dict[str, Any],
    hass: HomeAssistant | None = None,
) -> list[dict[str, Any]]:
    """Build OpenAI tool schemas for one ExternalTool declaration."""
    if getattr(declaration, "requires_hass", False):
        return declaration.build_specs(options, hass=hass)
    return declaration.build_specs(options)


def find_external_tool(name: str) -> ExternalTool | None:
    """Look up a declaration by tool name."""
    return next((tool for tool in _EXTERNAL_TOOLS if tool.name == name), None)


async def execute_external_tools(
    calls: list[tuple[Any, ExternalTool]],
    session: aiohttp.ClientSession,
    options: dict[str, Any],
    *,
    hass: HomeAssistant | None = None,
    on_start: Callable[[Any], None] | None = None,
    on_result: Callable[[Any, dict[str, Any]], None] | None = None,
) -> list[tuple[Any, dict[str, Any]]]:
    """Run a batch of external tools concurrently, preserving input order.

    Each declaration is invoked with the shared session/options; per-call
    trace callbacks fire around execution. Results align with ``calls``.
    """

    async def one(
        call: Any,  # noqa: ANN401 - gateway calls are loosely typed ToolInputs
        declaration: ExternalTool,
    ) -> tuple[Any, dict[str, Any]]:
        if on_start is not None:
            on_start(call)
        if getattr(declaration, "requires_hass", False):
            result = await declaration.execute(hass, options, call)
        else:
            result = await declaration.execute(session, options, call)
        if on_result is not None:
            on_result(call, result)
        return (call, result)

    return list(
        await asyncio.gather(*(one(call, declaration) for call, declaration in calls))
    )
