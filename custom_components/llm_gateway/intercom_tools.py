"""Household room-to-room broadcast & intercom tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import Context

from .coeffect_registry import CapabilityPlugin

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

INTERCOM_TOOL_NAME = "household_announce"


def _matching_announcers(hass: HomeAssistant, area_hint: str) -> tuple[list[str], list[str]]:
    """Return matching (assist_satellite.*, media_player.*) targets."""
    hint = str(area_hint or "").strip().casefold()
    satellites = [st.entity_id for st in hass.states.async_all("assist_satellite")]
    players = [
        st.entity_id
        for st in hass.states.async_all("media_player")
        if st.state not in {"unavailable", "unknown"}
    ]
    if not hint or any(w in hint for w in ("全屋", "所有", "全部", "大家", "家里")):
        return satellites, players
    sat_match = [
        eid
        for eid in satellites
        if hint in eid.casefold()
        or hint in str((hass.states.get(eid).attributes.get("friendly_name") or "")).casefold()
    ]
    mp_match = [
        eid
        for eid in players
        if hint in eid.casefold()
        or hint in str((hass.states.get(eid).attributes.get("friendly_name") or "")).casefold()
        or ("客厅" in hint and "ke_ting" in eid)
        or ("卧室" in hint and "wo_shi" in eid)
    ]
    return sat_match or ([] if mp_match else satellites[:1]), mp_match


async def async_broadcast_announcement(
    hass: HomeAssistant,
    message: str,
    *,
    target_area: str = "",
) -> dict[str, Any]:
    """Broadcast a spoken household message to satellites and/or media players."""
    msg = str(message or "").strip()
    if not msg:
        return {"ok": False, "error": "empty_message"}
    sats, players = _matching_announcers(hass, target_area)
    sent: list[str] = []
    ctx = Context()
    if sats and hass.services.has_service("assist_satellite", "announce"):
        for eid in sats:
            try:
                await hass.services.async_call(
                    "assist_satellite",
                    "announce",
                    {"entity_id": eid, "message": msg},
                    blocking=True,
                    context=ctx,
                )
                sent.append(eid)
            except Exception:  # noqa: BLE001
                pass
    if players and hass.services.has_service("tts", "speak"):
        tts_entities = list(hass.states.async_all("tts"))
        if tts_entities:
            tts_eid = tts_entities[0].entity_id
            for eid in players:
                try:
                    await hass.services.async_call(
                        "tts",
                        "speak",
                        {"entity_id": tts_eid, "media_player_entity_id": eid, "message": msg},
                        blocking=True,
                        context=ctx,
                    )
                    sent.append(eid)
                except Exception:  # noqa: BLE001
                    pass
    return {"ok": bool(sent), "targets": sent, "message": msg}


def _intercom_specs(hass: HomeAssistant | None) -> list[dict[str, Any]]:
    if hass is None:
        return []
    return [
        {
            "type": "function",
            "function": {
                "name": INTERCOM_TOOL_NAME,
                "description": "Broadcast an announcement to another room, speaker, or the whole household.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "description": "Spoken announcement text."},
                        "target_area": {"type": "string", "description": "Optional room ('客厅', '卧室') or '全屋'."},
                    },
                    "required": ["message"],
                },
            },
        }
    ]


async def _exec_intercom(hass: HomeAssistant, _opts: dict[str, Any], call: Any) -> dict[str, Any]:
    args = dict(getattr(call, "tool_args", None) or {})
    return await async_broadcast_announcement(
        hass,
        str(args.get("message") or ""),
        target_area=str(args.get("target_area") or ""),
    )


def _intercom_active(hass: HomeAssistant | None) -> bool:
    if hass is None:
        return False
    return bool(
        hass.services.has_service("assist_satellite", "announce")
        or (
            any(True for _ in hass.states.async_all("media_player"))
            and hass.services.has_service("tts", "speak")
        )
    )


class _IntercomPlugin(CapabilityPlugin):
    def is_active(self, hass: HomeAssistant | None) -> bool:
        return _intercom_active(hass)


INTERCOM_PLUGIN = _IntercomPlugin(
    name=INTERCOM_TOOL_NAME,
    spoken_hint="我帮你广播。",
    required_domains=(),
    required_services=(),
    allowed_task_families=("intercom", "home_control"),
    build_specs=_intercom_specs,
    execute=_exec_intercom,
    capability_group="intercom",
    capability_label="家庭广播传话",
    capability_summary="向指定房间或全屋音箱播报通知",
)
