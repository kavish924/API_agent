"""Gemini provider over the REST `generateContent` API (decision 2026-12-11).

Uses httpx directly, so no SDK is added. Structured output uses `responseJsonSchema`;
tools use function declarations with `parametersJsonSchema`. Gemini 3 models return a
thought signature with each function call, which must be sent back unchanged in the
next turn; it travels on `ToolCall.signature`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from guardian.common.llm import LLMError, LLMRequest, LLMResponse, Message, ToolCall

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
RETRY_STATUS = {429, 500, 502, 503, 504}
EMPTY_TURN = "(no response)"


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        http: httpx.Client,
        *,
        attempts: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 120.0,
    ) -> None:
        self._key = api_key
        self._http = http
        self._attempts = attempts
        self._sleep = sleep
        self._timeout = timeout

    def complete(self, request: LLMRequest) -> LLMResponse:
        body = build_body(request)
        url = ENDPOINT.format(model=request.model)
        for attempt in range(self._attempts):
            last = attempt + 1 == self._attempts
            try:
                response = self._http.post(
                    url, json=body, headers={"x-goog-api-key": self._key}, timeout=self._timeout
                )
            except httpx.TransportError as exc:  # timeouts, resets, protocol errors
                if last:
                    raise LLMError(f"Gemini request failed: {type(exc).__name__}: {exc}") from exc
                self._sleep(2.0 * 2**attempt)
                continue
            if response.status_code in RETRY_STATUS and not last:
                self._sleep(2.0 * 2**attempt)
                continue
            if response.status_code != 200:
                raise LLMError(f"Gemini returned {response.status_code}: {response.text[:500]}")
            try:
                payload = response.json()
            except ValueError as exc:
                raise LLMError(f"Gemini returned a body that is not JSON: {exc}") from exc
            if not isinstance(payload, dict):
                raise LLMError("Gemini returned a JSON body that is not an object")
            return parse_response(payload, structured=request.schema is not None)
        raise LLMError("Gemini: retries exhausted")  # pragma: no cover


def build_body(request: LLMRequest) -> dict[str, Any]:
    body: dict[str, Any] = {"contents": _contents(request.messages)}
    if request.system:
        body["systemInstruction"] = {"parts": [{"text": request.system}]}
    if request.tools:
        body["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parametersJsonSchema": tool.parameters,
                    }
                    for tool in request.tools
                ]
            }
        ]
    if request.schema is not None:
        body["generationConfig"] = {
            "responseMimeType": "application/json",
            "responseJsonSchema": request.schema,
        }
    return body


def _contents(messages: tuple[Message, ...]) -> list[dict[str, Any]]:
    names: dict[str, str] = {}
    contents: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "tool":
            part = {
                "functionResponse": {
                    "name": names.get(message.tool_call_id or "", "tool"),
                    "response": {"result": message.content},
                }
            }
            # Consecutive tool results go into one user turn, as Gemini expects.
            if contents and contents[-1]["role"] == "user" and contents[-1].get("_tools"):
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part], "_tools": True})
            continue
        parts: list[dict[str, Any]] = []
        if message.content:
            parts.append({"text": message.content})
        for call in message.tool_calls:
            names[call.id] = call.name
            item: dict[str, Any] = {"functionCall": {"name": call.name, "args": call.arguments}}
            if call.signature:
                item["thoughtSignature"] = call.signature
            parts.append(item)
        role = "model" if message.role == "assistant" else "user"
        # Gemini rejects an empty text part (400); a turn with no text and no call
        # (MALFORMED_FUNCTION_CALL, MAX_TOKENS, SAFETY) is replayed with a placeholder.
        contents.append({"role": role, "parts": parts or [{"text": EMPTY_TURN}]})
    for content in contents:
        content.pop("_tools", None)
    return contents


def parse_response(payload: dict[str, Any], *, structured: bool) -> LLMResponse:
    usage = payload.get("usageMetadata", {})
    tokens_in = int(usage.get("promptTokenCount", 0))
    # Thinking tokens are billed as output.
    tokens_out = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
    candidates = payload.get("candidates") or []
    if not candidates:
        reason = payload.get("promptFeedback", {}).get("blockReason", "no candidates")
        raise LLMError(f"Gemini returned no answer: {reason}")
    candidate = candidates[0]
    texts: list[str] = []
    calls: list[ToolCall] = []
    for index, part in enumerate(candidate.get("content", {}).get("parts", [])):
        if part.get("thought"):
            continue
        if "functionCall" in part:
            call = part["functionCall"]
            calls.append(
                ToolCall(
                    id=call.get("id") or f"call_{len(calls)}_{index}",
                    name=call["name"],
                    arguments=dict(call.get("args") or {}),
                    signature=part.get("thoughtSignature"),
                )
            )
        elif "text" in part:
            texts.append(part["text"])
    text = "".join(texts)
    finish = str(candidate.get("finishReason", "STOP"))
    stop = "tool_use" if calls else ("end" if finish == "STOP" else finish.lower())
    data: dict[str, Any] | None = None
    if structured and text:
        try:
            loaded = json.loads(text)
            data = loaded if isinstance(loaded, dict) else None
        except json.JSONDecodeError:
            data = None
    return LLMResponse(
        text=text,
        data=data,
        tool_calls=tuple(calls),
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        stop_reason=stop,
    )
