"""Tests for streaming final-answer voice path and provider stream failover."""
from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.components import conversation
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.llm_gateway.api import LLMGatewayClient
from custom_components.llm_gateway.const import CONF_PROVIDER_PROFILES, DOMAIN
from custom_components.llm_gateway.conversation import (
    LLMGatewayConversationEntity,
    _StreamSpeechSanitizer,
)
from custom_components.llm_gateway.providers import (
    async_stream_chat_completion_with_fallback,
    normalize_provider_profiles_json,
)
from custom_components.llm_gateway.router import ModelRoute


def _route() -> ModelRoute:
    return ModelRoute(
        kind="fast",
        model="primary-fast",
        max_tokens=64,
        timeout_s=10,
        extra_body={},
    )


class _FakeSSEStream:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = frames

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for f in self._frames:
            yield f


class _FakeResp:
    def __init__(self, status: int, frames: list[bytes], body: str = "") -> None:
        self.status = status
        self.content = _FakeSSEStream(frames)
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


def test_stream_speech_sanitizer() -> None:
    s = _StreamSpeechSanitizer()
    chunks = [s.feed("**客厅灯**"), s.feed("已打开，"), s.feed("室温24度。"), s.flush()]
    joined = "".join(chunks)
    assert "**" not in joined
    assert joined == "客厅灯已打开，室温24度。"


async def test_stream_fallback_before_first_delta(hass: HomeAssistant, monkeypatch) -> None:
    session = async_get_clientsession(hass)
    client = LLMGatewayClient(session, "https://primary.test/v1", "k1")
    options = {
        CONF_PROVIDER_PROFILES: normalize_provider_profiles_json(
            {
                "providers": [
                    {
                        "name": "fallback",
                        "base_url": "https://fallback.test/v1",
                        "api_key": "k2",
                        "models": {"fast": "fallback-fast"},
                    }
                ]
            }
        )
    }

    calls: list[str] = []

    def _fake_post(url: str, **_kwargs):
        calls.append(url)
        if "primary.test" in url:
            return _FakeResp(503, [], body="busy")
        frames = [
            f"data: {json.dumps({'choices': [{'delta': {'content': '好的，'}}]})}\n\n".encode(),
            f"data: {json.dumps({'choices': [{'delta': {'content': '已打开。'}, 'finish_reason': 'stop'}]})}\n\n".encode(),
            b"data: [DONE]\n\n",
        ]
        return _FakeResp(200, frames)

    monkeypatch.setattr(session, "post", _fake_post)

    deltas: list[str] = []
    result = None
    async for ev in async_stream_chat_completion_with_fallback(
        session=session,
        primary_client=client,
        route=_route(),
        options=options,
        messages=[{"role": "user", "content": "打开灯"}],
        tools=None,
        tool_choice=None,
        temperature=0.3,
        top_p=1.0,
        processing_cues=False,
    ):
        if ev["type"] == "delta":
            deltas.append(ev["content"])
        elif ev["type"] == "result":
            result = ev["result"]

    assert len(calls) == 2
    assert "".join(deltas) == "好的，已打开。"
    assert result is not None
    assert result.provider["name"] == "fallback"
    assert result.provider["fallback_used"] is True


async def test_conversation_streams_deltas_when_delta_listener_present(
    hass: HomeAssistant, monkeypatch
) -> None:
    """_async_handle_message streams cleaned tokens into chat_log.delta_listener on tool-free turns."""
    entry = MockConfigEntry(domain=DOMAIN, data={"base_url": "https://primary.test/v1", "api_key": "k1"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity = LLMGatewayConversationEntity(entry)
    entity.hass = hass
    entity.entity_id = "conversation.llm_gateway"
    session = entry.runtime_data.session

    def _fake_post(_url: str, **_kwargs):
        frames = [
            f"data: {json.dumps({'choices': [{'delta': {'content': '**今天**天'}}]})}\n\n".encode(),
            f"data: {json.dumps({'choices': [{'delta': {'content': '气晴朗。'}, 'finish_reason': 'stop'}]})}\n\n".encode(),
            b"data: [DONE]\n\n",
        ]
        return _FakeResp(200, frames)

    monkeypatch.setattr(session, "post", _fake_post)

    streamed_deltas: list[dict[str, Any]] = []
    chat_log = conversation.ChatLog(hass, conversation_id="conv-stream-1")
    chat_log.delta_listener = lambda _log, delta: streamed_deltas.append(dict(delta))
    chat_log.content.append(conversation.UserContent(content="讲个短句"))

    user_input = conversation.ConversationInput(
        text="讲个短句",
        context=None,
        conversation_id="conv-stream-1",
        device_id=None,
        satellite_id=None,
        language="zh",
        agent_id=entity.entity_id,
    )
    res = await entity._async_handle_message(user_input, chat_log)

    spoken_text = "".join(str(d.get("content") or "") for d in streamed_deltas)
    assert "**" not in spoken_text
    assert spoken_text == "今天天气晴朗。"
    assert res.response.speech["plain"]["speech"] == "今天天气晴朗。"

