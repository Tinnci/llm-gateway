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


DEFAULT_TIME_CONTEXT_MAX_SESSIONS = 128
DEFAULT_TIME_CONTEXT_TTL_S = 3600.0
DEFAULT_CANCELLED_TURNS_MAX = 256
DEFAULT_CANCELLED_TURNS_TTL_S = 3600.0
DEFAULT_DEEP_TASK_MAX_RECORDS = 64
DEFAULT_DEEP_TASK_TTL_S = 86400.0


class BoundedSessionDict(dict[str, dict[str, Any]]):
    """Dict subclass with LRU capacity bound and TTL expiry for session state."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_TIME_CONTEXT_MAX_SESSIONS,
        ttl_s: float = DEFAULT_TIME_CONTEXT_TTL_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__()
        self._max_entries = max(1, int(max_entries))
        self._ttl_s = max(0.0, float(ttl_s))
        self._clock = clock or time.monotonic
        self._touched: dict[str, float] = {}

    def prune(self) -> None:
        """Evict expired and least-recently-used entries beyond capacity."""
        now = self._clock()
        if self._ttl_s > 0:
            expired = [
                key
                for key, ts in self._touched.items()
                if (now - ts) > self._ttl_s
            ]
            for key in expired:
                self._touched.pop(key, None)
                super().pop(key, None)
        while len(self) > self._max_entries:
            oldest = next(iter(self._touched), None)
            if oldest is None:
                oldest = next(iter(self))
            self._touched.pop(oldest, None)
            super().pop(oldest, None)

    def _touch(self, key: str) -> None:
        self._touched.pop(key, None)
        self._touched[key] = self._clock()

    def __setitem__(self, key: str, value: dict[str, Any]) -> None:
        super().__setitem__(key, value)
        self._touch(key)
        self.prune()

    def setdefault(
        self, key: str, default: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.prune()
        if key in self:
            self._touch(key)
            return super().__getitem__(key)
        value = {} if default is None else default
        super().__setitem__(key, value)
        self._touch(key)
        self.prune()
        return value

    def __getitem__(self, key: str) -> dict[str, Any]:
        value = super().__getitem__(key)
        self._touch(key)
        return value

    def __delitem__(self, key: str) -> None:
        self._touched.pop(key, None)
        super().__delitem__(key)

    def pop(self, key: str, *args: object) -> object:
        self._touched.pop(key, None)
        return super().pop(key, *args)

    def clear(self) -> None:
        self._touched.clear()
        super().clear()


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
    time_context_state: dict[str, dict[str, Any]] = field(
        default_factory=BoundedSessionDict
    )
    guest_mode: bool = False
    latest_ui_card: dict[str, Any] | None = None
    household_mode: Any = None


class TurnController:
    """Track current turn generation per spatial scope and LIFO turn disposers."""

    def __init__(
        self,
        *,
        max_cancelled: int = DEFAULT_CANCELLED_TURNS_MAX,
        cancelled_ttl_s: float = DEFAULT_CANCELLED_TURNS_TTL_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.current_turn_id = ""
        self.generation = 0
        self._current_by_scope: dict[str, str] = {}
        self._generation_by_scope: dict[str, int] = {}
        self._cancelled: dict[str, dict[str, Any]] = {}
        self._cancelled_at: dict[str, float] = {}
        self._max_cancelled = max(1, int(max_cancelled))
        self._cancelled_ttl_s = max(0.0, float(cancelled_ttl_s))
        self._clock = clock or time.monotonic
        self._disposers: dict[str, list[Callable[[], Any]]] = {}

    def _prune_cancelled(self) -> None:
        now = self._clock()
        if self._cancelled_ttl_s > 0:
            expired = [
                turn_id
                for turn_id, ts in self._cancelled_at.items()
                if (now - ts) > self._cancelled_ttl_s
            ]
            for turn_id in expired:
                self._cancelled_at.pop(turn_id, None)
                self._cancelled.pop(turn_id, None)
        while len(self._cancelled) > self._max_cancelled:
            oldest = next(iter(self._cancelled))
            self._cancelled.pop(oldest, None)
            self._cancelled_at.pop(oldest, None)

    def start(self, turn_id: str, *, scope: str = "default") -> TurnStart:
        """Start a new turn within *scope* and mark that scope's prior turn stale."""
        self._prune_cancelled()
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
            self._cancelled.pop(previous, None)
            self._cancelled[previous] = {
                "reason": cancel_reason,
                "superseded_by": turn_id,
                "generation": gen,
                "scope": norm_scope,
            }
            self._cancelled_at[previous] = self._clock()
            self._prune_cancelled()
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

    def __init__(  # noqa: PLR0913 - explicit lifecycle bounds for deep task records
        self,
        hass: HomeAssistant,
        client: LLMGatewayClient,
        session: aiohttp.ClientSession,
        options_getter: Callable[[], Mapping[str, Any]],
        provider_selector: ProviderSelector,
        *,
        max_records: int = DEFAULT_DEEP_TASK_MAX_RECORDS,
        record_ttl_s: float = DEFAULT_DEEP_TASK_TTL_S,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        self._hass = hass
        self._client = client
        self._session = session
        self._options_getter = options_getter
        self._provider_selector = provider_selector
        self._max_records = max(1, int(max_records))
        self._record_ttl_s = max(0.0, float(record_ttl_s))
        self._wall_clock = wall_clock or time.time
        self.records: dict[str, DeepTaskRecord] = {}

    def _prune_records(self) -> None:
        now = self._wall_clock()
        active_statuses = {"queued", "running"}
        if self._record_ttl_s > 0:
            expired = [
                task_id
                for task_id, record in self.records.items()
                if record.status not in active_statuses
                and (now - record.created_at) > self._record_ttl_s
            ]
            for task_id in expired:
                self.records.pop(task_id, None)
        if len(self.records) > self._max_records:
            terminal = sorted(
                (
                    (record.created_at, task_id)
                    for task_id, record in self.records.items()
                    if record.status not in active_statuses
                ),
                key=lambda item: item[0],
            )
            excess = len(self.records) - self._max_records
            for _created_at, task_id in terminal[:excess]:
                self.records.pop(task_id, None)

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
        self._prune_records()
        task_id = ulid.ulid_now()
        self.records[task_id] = DeepTaskRecord(
            id=task_id,
            request=user_text,
            model=route.model,
            created_at=self._wall_clock(),
        )
        self._prune_records()
        self._hass.async_create_task(
            self._async_run(task_id, route, messages, temperature, top_p),
            name=f"{DOMAIN}_deep_task_{task_id}",
        )
        return task_id

    def snapshot(self) -> list[dict[str, Any]]:
        """Return task records for the Voice Harness panel."""
        self._prune_records()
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
