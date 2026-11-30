"""Runtime data for the LLM Gateway config entry."""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.util import ulid

from .api import LLMGatewayClient, LLMGatewayError
from .const import DOMAIN, LOGGER
from .providers import ProviderSelector, async_chat_completion_with_fallback

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import aiohttp
    from homeassistant.core import HomeAssistant

    from .feedback import VoiceFeedbackStore
    from .first_response_audio import FirstResponsePlayer
    from .memory import VoiceMemory
    from .router import ModelRoute
    from .traces import TraceStore
    from .voice_runs import VoiceRunRecorder


@dataclass(slots=True)
class DeepTaskRecord:
    """A queued/running/completed deep-model task."""

    id: str
    request: str
    model: str
    status: str = "queued"
    result: str | None = None
    error: str | None = None
    provider: dict[str, Any] | None = None
    provider_attempts: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class TurnToken:
    """Generation token for one active assistant turn."""

    turn_id: str
    generation: int
    scope: str = "default"


@dataclass(frozen=True, slots=True)
class TurnStart:
    """Result of starting a new assistant turn."""

    token: TurnToken
    cancelled_turn_id: str = ""
    cancel_reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Return trace-safe turn controller metadata."""
        return {
            "turn_id": self.token.turn_id,
            "generation": self.token.generation,
            "cancelled_turn_id": self.cancelled_turn_id,
            "cancel_reason": self.cancel_reason,
        }


@dataclass(slots=True)
class LLMGatewayRuntimeData:
    """Runtime objects shared by Gateway platforms."""

    client: LLMGatewayClient
    session: aiohttp.ClientSession
    memory: VoiceMemory
    deep_tasks: DeepTaskManager
    trace_store: TraceStore
    feedback: VoiceFeedbackStore
    first_response_player: FirstResponsePlayer
    provider_selector: ProviderSelector
    voice_runs: VoiceRunRecorder
    turn_controller: TurnController
    time_context_state: dict[str, dict[str, float]] = field(default_factory=dict)
    guest_mode: bool = False
    latest_ui_card: dict[str, Any] | None = None
    household_mode: Any = None


class TurnController:
    """Track current turn generation per spatial scope and LIFO turn disposers."""

    def __init__(self) -> None:
        self.current_turn_id = ""
        self.generation = 0
        self._current_by_scope: dict[str, str] = {}
        self._generation_by_scope: dict[str, int] = {}
        self._cancelled: dict[str, dict[str, Any]] = {}
        self._disposers: dict[str, list[Callable[[], Any]]] = {}

    def start(self, turn_id: str, *, scope: str = "default") -> TurnStart:
        """Start a new turn within *scope* and mark that scope's prior turn stale."""
        norm_scope = str(scope or "default").strip() or "default"
        previous = self._current_by_scope.get(norm_scope, "")
        gen = self._generation_by_scope.get(norm_scope, 0) + 1
        self._generation_by_scope[norm_scope] = gen
        self._current_by_scope[norm_scope] = turn_id
        self.generation = gen
        self.current_turn_id = turn_id
        cancelled_turn_id = ""
        cancel_reason = ""
        if previous and previous != turn_id:
            cancelled_turn_id = previous
            cancel_reason = "superseded_by_new_turn"
            self._cancelled[previous] = {
                "reason": cancel_reason,
                "superseded_by": turn_id,
                "generation": gen,
                "scope": norm_scope,
            }
        return TurnStart(
            token=TurnToken(turn_id=turn_id, generation=gen, scope=norm_scope),
            cancelled_turn_id=cancelled_turn_id,
            cancel_reason=cancel_reason,
        )

    def is_current(self, token: TurnToken) -> bool:
        """Return whether a token still owns its active scope turn."""
        return (
            self._current_by_scope.get(token.scope) == token.turn_id
            and self._generation_by_scope.get(token.scope) == token.generation
            and token.turn_id not in self._cancelled
        )

    def register_disposer(
        self, token: TurnToken, disposer: Callable[[], Any]
    ) -> None:
        """Attach a LIFO revertible-effect callback to a turn."""
        if not callable(disposer):
            return
        self._disposers.setdefault(token.turn_id, []).append(disposer)

    async def async_dispose_turn(self, turn_id: str) -> int:
        """Run and clear revertible-effect callbacks in LIFO order."""
        callbacks = self._disposers.pop(turn_id, [])
        ran = 0
        for fn in reversed(callbacks):
            try:
                res = fn()
                if inspect.isawaitable(res):
                    await res
                ran += 1
            except Exception:  # noqa: BLE001 - every inverse op must attempt cleanup
                LOGGER.warning("Turn disposer failed turn_id=%s", turn_id, exc_info=True)
        return ran

    def finish(self, token: TurnToken) -> None:
        """Clear the active scope turn if it still belongs to this token."""
        if self.is_current(token):
            self._current_by_scope.pop(token.scope, None)
            if self.current_turn_id == token.turn_id:
                self.current_turn_id = ""

    async def async_finish(self, token: TurnToken) -> int:
        """Complete a turn and unwind all remaining turn-scoped disposers in LIFO order."""
        self.finish(token)
        return await self.async_dispose_turn(token.turn_id)

    def stale_attrs(self, token: TurnToken) -> dict[str, Any]:
        """Return trace-safe metadata explaining why a token is stale."""
        cancel = self._cancelled.get(token.turn_id, {})
        return {
            "turn_id": token.turn_id,
            "generation": token.generation,
            "scope": token.scope,
            "current_turn_id": self._current_by_scope.get(token.scope, ""),
            "current_generation": self._generation_by_scope.get(token.scope, 0),
            "cancel_reason": str(cancel.get("reason") or "not_current_turn"),
            "superseded_by": str(cancel.get("superseded_by") or ""),
        }


class DeepTaskManager:
    """Run deep-model tasks outside the voice critical path."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: LLMGatewayClient,
        session: aiohttp.ClientSession,
        options_getter: Callable[[], Mapping[str, Any]],
        provider_selector: ProviderSelector,
    ) -> None:
        self._hass = hass
        self._client = client
        self._session = session
        self._options_getter = options_getter
        self._provider_selector = provider_selector
        self.records: dict[str, DeepTaskRecord] = {}

    def submit(
        self,
        *,
        route: ModelRoute,
        messages: list[dict[str, Any]],
        user_text: str,
        temperature: float,
        top_p: float,
    ) -> str:
        """Submit a deep-model task and return its id."""
        task_id = ulid.ulid_now()
        self.records[task_id] = DeepTaskRecord(
            id=task_id, request=user_text, model=route.model
        )
        self._hass.async_create_task(
            self._async_run(task_id, route, messages, temperature, top_p),
            name=f"{DOMAIN}_deep_task_{task_id}",
        )
        return task_id

    def snapshot(self) -> list[dict[str, Any]]:
        """Return task records for the Voice Harness panel."""
        return [
            {
                "id": record.id,
                "request": record.request,
                "model": record.model,
                "status": record.status,
                "result": record.result,
                "error": record.error,
                "provider": record.provider,
                "provider_attempts": record.provider_attempts,
                "created_at": record.created_at,
            }
            for record in sorted(
                self.records.values(), key=lambda item: item.created_at, reverse=True
            )
        ]

    async def _async_run(
        self,
        task_id: str,
        route: ModelRoute,
        messages: list[dict[str, Any]],
        temperature: float,
        top_p: float,
    ) -> None:
        record = self.records[task_id]
        record.status = "running"
        try:
            result = await async_chat_completion_with_fallback(
                session=self._session,
                primary_client=self._client,
                route=route,
                options=dict(self._options_getter()),
                messages=messages,
                tools=None,
                tool_choice=None,
                temperature=temperature,
                top_p=top_p,
                selector=self._provider_selector,
                processing_cues=False,
            )
            message = result.message
        except LLMGatewayError as err:
            record.status = "error"
            record.error = str(err)
            LOGGER.warning("Deep task failed task_id=%s error=%s", task_id, err)
            persistent_notification.async_create(
                self._hass,
                f"深度分析任务失败：{err}",
                title="LLM Gateway 深度任务",
                notification_id=f"{DOMAIN}_{task_id}",
            )
            return

        record.status = "complete"
        record.provider = result.provider
        record.provider_attempts = result.attempts
        record.model = str(result.provider.get("model") or record.model)
        record.result = str(message.get("content") or "").strip()
        persistent_notification.async_create(
            self._hass,
            record.result or "深度分析完成，但模型没有返回正文。",
            title="LLM Gateway 深度任务完成",
            notification_id=f"{DOMAIN}_{task_id}",
        )
