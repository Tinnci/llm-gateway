"""Read-only projections for programmatic Voice Harness inspection."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class RunQuery:
    """Validated filters for one newest-first run page."""

    limit: int
    cursor: str | None = None
    since: datetime | None = None
    status: str | None = None
    route: str | None = None
    provider: str | None = None
    capability: str | None = None
    outcome: str | None = None
    failure_stage: str | None = None
    contains: str | None = None
    has_error: bool | None = None


def run_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Return the bounded fields needed to choose a run for investigation."""
    route = record.get("route") if isinstance(record.get("route"), dict) else {}
    turn = (
        record.get("turn_summary")
        if isinstance(record.get("turn_summary"), dict)
        else {}
    )
    errors = record.get("errors") if isinstance(record.get("errors"), list) else []
    tools = turn.get("tools") if isinstance(turn.get("tools"), list) else []
    harness_loop = (
        route.get("harness_loop") if isinstance(route.get("harness_loop"), dict) else {}
    )
    verdict_value = harness_loop.get("outcome_verdict") or route.get("outcome_verdict")
    verdict = verdict_value if isinstance(verdict_value, dict) else {}
    answerable = verdict.get("answerable")
    terminal_outcome = str(
        harness_loop.get("terminal_outcome") or route.get("terminal_outcome") or ""
    )
    record_status = str(record.get("status") or "")
    terminal_failure = terminal_outcome in {"blocked", "error", "failed"} or (
        not terminal_outcome
        and record_status in {"blocked", "error", "failed", "stale"}
    )
    outcome = (
        "answered"
        if answerable is True
        else "not_answered"
        if answerable is False
        else terminal_outcome or str(record.get("status") or "")
    )
    failure_stage = (
        str(
            harness_loop.get("stop_reason")
            or verdict.get("reason")
            or route.get("failure_stage")
            or ""
        )
        if answerable is False
        else ""
    )
    provider = route.get("provider")
    provider_name = (
        str(provider.get("name") or "")
        if isinstance(provider, dict)
        else str(provider or "")
    )
    return {
        "schema_version": int(record.get("schema_version") or 0),
        "run_id": str(record.get("run_id") or record.get("id") or ""),
        "created_at": str(record.get("created_at") or ""),
        "conversation_id": str(record.get("conversation_id") or ""),
        "status": record_status,
        "user_text": str(record.get("user_text") or ""),
        "assistant_text": str(record.get("assistant_text") or ""),
        "final_speech_text": str(record.get("final_speech_text") or ""),
        "interaction": _interaction_facts(record),
        "route": {
            "kind": str(route.get("kind") or turn.get("route") or ""),
            "model": str(route.get("model") or ""),
            "provider": provider_name,
        },
        "task_family": str(turn.get("task_family") or ""),
        "task_type": str(turn.get("task_type") or ""),
        "capability": str(turn.get("matched_capability") or ""),
        "outcome": outcome,
        "terminal_outcome": terminal_outcome,
        "failure_stage": failure_stage,
        "harness_loop": {
            "name": str(harness_loop.get("name") or ""),
            "step_count": int(harness_loop.get("step_count") or 0),
            "stop_reason": str(harness_loop.get("stop_reason") or ""),
            "answerable": answerable,
            "target_covered": verdict.get("target_covered"),
            "total_duration_ms": int(harness_loop.get("total_duration_ms") or 0),
            "final_phase": str(harness_loop.get("final_phase") or ""),
        },
        "latency_ms": int(record.get("latency_ms") or 0),
        "tools": [str(tool) for tool in tools[:20]],
        "error_count": len(errors),
        "terminal_error_count": len(errors) if terminal_failure else 0,
        "recovered_error_count": 0 if terminal_failure else len(errors),
        "error_types": sorted(
            {
                str(error.get("type") or "unknown")
                for error in errors
                if isinstance(error, dict)
            }
        ),
        "has_raw_payload": isinstance(record.get("raw_payload"), dict),
    }


def _interaction_facts(record: dict[str, Any]) -> dict[str, Any]:
    """Keep the daily surface grounded without loading a diagnostic trace."""
    precomputed = record.get("interaction")
    if isinstance(precomputed, dict):
        return deepcopy(precomputed)
    intent_text = str(record.get("user_text") or "")
    observations = []
    dispatches = []
    for span in record.get("timeline_spans") or []:
        attrs = span.get("attrs") or {}
        if span.get("stage") == "route_decision":
            intent_text = str(attrs.get("effective_text") or intent_text)
        elif span.get("stage") == "local_state_render":
            observations.append(
                {
                    "source": attrs.get("source", ""),
                    "answerable": attrs.get("answerable"),
                    "reason": attrs.get("outcome_reason", ""),
                    "entities": deepcopy((attrs.get("entities") or [])[:5]),
                }
            )
        elif span.get("stage") == "local_capability_execute":
            dispatches.extend(deepcopy(attrs.get("service_calls") or []))
    return {
        "intent_text": intent_text,
        "observations": observations[:5],
        "dispatches": dispatches[:20],
    }


def query_runs(  # noqa: PLR0912 - each field is an independent API filter.
    records: list[dict[str, Any]], query: RunQuery
) -> dict[str, Any]:
    """Filter newest-first trace records and return one cursor page."""
    needle = (query.contains or "").casefold()
    filtered = []
    for record in records:
        summary = run_summary(record)
        if query.since is not None:
            created_at = _parse_datetime(summary["created_at"])
            if created_at is None or created_at < query.since:
                continue
        if query.status and summary["status"] != query.status:
            continue
        if query.route and summary["route"]["kind"] != query.route:
            continue
        if query.provider and summary["route"]["provider"] != query.provider:
            continue
        if query.capability and summary["capability"] != query.capability:
            continue
        if query.outcome and summary["outcome"] != query.outcome:
            continue
        if query.failure_stage and summary["failure_stage"] != query.failure_stage:
            continue
        if (
            query.has_error is not None
            and (summary["terminal_error_count"] > 0) != query.has_error
        ):
            continue
        if (
            needle
            and needle
            not in "\n".join(
                (
                    summary["user_text"],
                    summary["assistant_text"],
                    summary["final_speech_text"],
                )
            ).casefold()
        ):
            continue
        filtered.append(summary)

    start = 0
    if query.cursor:
        positions = [
            index
            for index, item in enumerate(filtered)
            if item["run_id"] == query.cursor
        ]
        if not positions:
            raise ValueError("cursor does not match the filtered run set")
        start = positions[0] + 1
    page = filtered[start : start + query.limit]
    has_more = start + len(page) < len(filtered)
    return {
        "records": page,
        "has_more": has_more,
        "next_cursor": page[-1]["run_id"] if has_more and page else None,
    }


def query_events(
    record: dict[str, Any],
    *,
    event_types: tuple[str, ...] = (),
    source: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return matching append-only events from one run."""
    events = record.get("event_stream")
    if not isinstance(events, list):
        return []
    return [
        event
        for event in events
        if isinstance(event, dict)
        and _matches_event_type(str(event.get("event_type") or ""), event_types)
        and (not source or str(event.get("source") or "") == source)
        and (not status or _event_status(event) == status)
    ]


def compare_runs(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Compare investigation-relevant outcomes without returning both full records."""
    left_summary = run_summary(left)
    right_summary = run_summary(right)
    left_events = _event_types(left)
    right_events = _event_types(right)
    left_tools = set(left_summary["tools"])
    right_tools = set(right_summary["tools"])
    left_errors = set(left_summary["error_types"])
    right_errors = set(right_summary["error_types"])
    return {
        "left_run_id": left_summary["run_id"],
        "right_run_id": right_summary["run_id"],
        "status": {"left": left_summary["status"], "right": right_summary["status"]},
        "route": {
            "left": left_summary["route"],
            "right": right_summary["route"],
            "changed": left_summary["route"] != right_summary["route"],
        },
        "latency_ms": {
            "left": left_summary["latency_ms"],
            "right": right_summary["latency_ms"],
            "delta": right_summary["latency_ms"] - left_summary["latency_ms"],
        },
        "reply_changed": (
            left_summary["assistant_text"] != right_summary["assistant_text"]
        ),
        "outcome": {
            "left": left_summary["outcome"],
            "right": right_summary["outcome"],
            "changed": left_summary["outcome"] != right_summary["outcome"],
        },
        "terminal_outcome": {
            "left": left_summary["terminal_outcome"],
            "right": right_summary["terminal_outcome"],
            "changed": left_summary["terminal_outcome"]
            != right_summary["terminal_outcome"],
        },
        "harness_loop": {
            "left": left_summary["harness_loop"],
            "right": right_summary["harness_loop"],
            "changed": left_summary["harness_loop"] != right_summary["harness_loop"],
        },
        "tools": {
            "added": sorted(right_tools - left_tools),
            "removed": sorted(left_tools - right_tools),
        },
        "error_types": {
            "added": sorted(right_errors - left_errors),
            "removed": sorted(left_errors - right_errors),
        },
        "event_types": {
            "added": sorted(right_events - left_events),
            "removed": sorted(left_events - right_events),
        },
    }


def _matches_event_type(value: str, patterns: tuple[str, ...]) -> bool:
    if not patterns:
        return True
    return any(
        value.startswith(pattern[:-1]) if pattern.endswith("*") else value == pattern
        for pattern in patterns
    )


def _event_types(record: dict[str, Any]) -> set[str]:
    events = record.get("event_stream")
    if not isinstance(events, list):
        return set()
    return {
        str(event.get("event_type") or "")
        for event in events
        if isinstance(event, dict) and event.get("event_type")
    }


def _event_status(event: dict[str, Any]) -> str:
    direct = event.get("status")
    if direct:
        return str(direct)
    payload = event.get("payload")
    return str(payload.get("status") or "") if isinstance(payload, dict) else ""


def _parse_datetime(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None
