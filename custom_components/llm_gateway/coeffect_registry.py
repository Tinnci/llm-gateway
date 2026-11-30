"""Reactive coeffect-based capability plugin runtime (Spatiotemporal Composability)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from homeassistant.core import HomeAssistant


@dataclass(frozen=True, slots=True)
class CapabilityPlugin:
    """Self-contained household capability declaring live HA coeffects."""

    name: str
    spoken_hint: str
    required_domains: tuple[str, ...]
    required_services: tuple[tuple[str, str], ...]
    allowed_task_families: tuple[str, ...]
    build_specs: Callable[[HomeAssistant | None], list[dict[str, Any]]]
    execute: Callable[[HomeAssistant, dict[str, Any], Any], Awaitable[dict[str, Any]]]
    prompt_hint: str = ""
    capability_group: str = ""
    capability_label: str = ""
    capability_summary: str = ""

    def is_active(self, hass: HomeAssistant | None) -> bool:
        """Return True iff every declared domain/service coeffect is currently satisfied."""
        if hass is None:
            return False
        services = getattr(hass, "services", None)
        for domain, service in self.required_services:
            if services is None or not callable(getattr(services, "has_service", None)):
                return False
            if not services.has_service(domain, service):
                return False
        states = getattr(hass, "states", None)
        for domain in self.required_domains:
            if states is None or not any(True for _ in states.async_all(domain)):
                return False
        return True
