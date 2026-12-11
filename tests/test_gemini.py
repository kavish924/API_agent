"""Gemini REST provider: request shape and response parsing, with a mock transport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from guardian.common.gemini import GeminiProvider, build_body, parse_response
from guardian.common.llm import LLMError, LLMRequest, Message, ToolCall, ToolSpec

TOOL = ToolSpec("read_file", "Read a file.", {"type": "object", "properties": {}})


def test_tool_turns_round_trip_the_thought_signature() -> None:
    call = ToolCall("c1", "read_file", {"path": "a.py"}, signature="SIG")
    request = LLMRequest(
        model="m",
        system="sys",
        messages=(
            Message("user", "fix it"),
            Message("assistant", "", tool_calls=(call,)),
            Message("tool", "x = 1", tool_call_id="c1"),
        ),
        tools=(TOOL,),
    )
    body = build_body(request)
    assert body["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert body["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == TOOL.parameters
    model_turn, tool_turn = body["contents"][1], body["contents"][2]
    assert model_turn == {
        "role": "model",
        "parts": [
            {
                "functionCall": {"name": "read_file", "args": {"path": "a.py"}},
                "thoughtSignature": "SIG",
            }
        ],
    }
    assert tool_turn == {
        "role": "user",
        "parts": [{"functionResponse": {"name": "read_file", "response": {"result": "x = 1"}}}],
    }


def test_function_calls_and_usage_are_parsed() -> None:
    payload: dict[str, Any] = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "thinking", "thought": True},
                        {
                            "functionCall": {"name": "cannot_fix", "args": {"reason": "r"}},
                            "thoughtSignature": "S",
                        },
                    ]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 3,
            "thoughtsTokenCount": 7,
        },
    }
    response = parse_response(payload, structured=False)
    assert response.tool_calls[0].name == "cannot_fix"
    assert response.tool_calls[0].signature == "S"
    assert (response.tokens_in, response.tokens_out, response.stop_reason) == (10, 10, "tool_use")
    assert response.text == ""


def test_structured_output_is_decoded() -> None:
    payload = {"candidates": [{"content": {"parts": [{"text": '{"a": 1}'}]}}]}
    assert parse_response(payload, structured=True).data == {"a": 1}


def test_retries_then_raises_on_errors() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-goog-api-key"])
        if len(seen) == 1:
            return httpx.Response(503)
        if len(seen) == 2:
            body = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
            return httpx.Response(200, content=json.dumps(body))
        return httpx.Response(400, text="bad")

    provider = GeminiProvider(
        "k", httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None
    )
    request = LLMRequest(model="m", system="", messages=(Message("user", "hi"),))
    assert provider.complete(request).text == "ok"
    with pytest.raises(LLMError, match="400"):
        provider.complete(request)
    assert seen == ["k", "k", "k"]
