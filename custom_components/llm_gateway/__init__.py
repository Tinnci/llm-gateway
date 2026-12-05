"""The LLM Gateway integration: an OpenAI-compatible conversation agent."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import LLMGatewayClient
from .const import CONF_BASE_URL, DEFAULT_BASE_URL, DOMAIN
from .feedback import VoiceFeedbackStore
from .first_response_audio import FirstResponsePlayer
from .household_mode import HouseholdModeManager
from .memory import VoiceMemory
from .panel import async_setup_panel
from .providers import ProviderSelector
from .runtime import DeepTaskManager, LLMGatewayRuntimeData, TurnController
from .traces import TraceStore
from .voice_runs import VoiceRunRecorder

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

    from .config_entry import LLMGatewayConfigEntry

PLATFORMS = [Platform.CONVERSATION]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """Set up domain-level resources for LLM Gateway."""
    await async_setup_panel(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LLMGatewayConfigEntry) -> bool:
    """Set up LLM Gateway from a config entry."""
    session = async_get_clientsession(hass)
    client = LLMGatewayClient(
        session,
        entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL),
        entry.data[CONF_API_KEY],
    )

    # Configuration validates credentials; requests report provider availability.
    # Local history and fallback routing remain available during provider outages.
    memory = VoiceMemory(hass, entry.entry_id, save_delay_s=15.0)
    await memory.async_load()
    trace_store = TraceStore(hass, entry.entry_id, save_delay_s=15.0)
    await trace_store.async_load()
    feedback = VoiceFeedbackStore()
    first_response_player = FirstResponsePlayer(hass, feedback, lambda: entry.options)
    provider_selector = ProviderSelector()
    entry.runtime_data = LLMGatewayRuntimeData(
        client=client,
        session=session,
        memory=memory,
        trace_store=trace_store,
        feedback=feedback,
        first_response_player=first_response_player,
        provider_selector=provider_selector,
        voice_runs=VoiceRunRecorder(),
        turn_controller=TurnController(),
        deep_tasks=DeepTaskManager(
            hass,
            client,
            session,
            lambda: entry.options,
            provider_selector,
        ),
    )
    household_mode = HouseholdModeManager(
        hass, entry.runtime_data, entry_id=entry.entry_id
    )
    await household_mode.async_load()
    entry.runtime_data.household_mode = household_mode
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LLMGatewayConfigEntry) -> bool:
    """Unload a config entry."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        if hasattr(runtime, "memory"):
            await runtime.memory.async_flush()
        if hasattr(runtime, "trace_store"):
            await runtime.trace_store.async_flush()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(
    hass: HomeAssistant, entry: LLMGatewayConfigEntry
) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)
