import json
import os
from collections.abc import Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import cast

from agents import Agent, ModelSettings, Runner, gen_trace_id, trace
from agents.mcp import MCPServerSse
from anthropic import AsyncAnthropic
from anthropic.types import MessageParam, ToolParam
from mcp import ClientSession
from mcp.client.sse import sse_client

from env_config import (
    CLIENT_SESSION_TIMEOUT_SECONDS,
    CLIENT_SESSION_TIMEOUT_SECONDS_MAX,
    CLIENT_SESSION_TIMEOUT_SECONDS_MIN,
    DEFAULT_CLIENT_SESSION_TIMEOUT_SECONDS,
)


def _read_client_session_timeout() -> int:
    raw = os.environ.get(CLIENT_SESSION_TIMEOUT_SECONDS, "")
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_CLIENT_SESSION_TIMEOUT_SECONDS
    if not (
        CLIENT_SESSION_TIMEOUT_SECONDS_MIN
        <= seconds
        <= CLIENT_SESSION_TIMEOUT_SECONDS_MAX
    ):
        return DEFAULT_CLIENT_SESSION_TIMEOUT_SECONDS
    return seconds


_anthropic_display_name = "Claude Sonnet 4.6"
_openai_display_name = "OpenAI GPT-4.1"
_gemini_display_name = "Google Gemini"

_CREDENTIAL_KEYS = (
    "EDGE_URL",
    "EDGE_API_CLIENT_ID",
    "EDGE_API_CLIENT_SECRET",
    "VALIDATE_CERTIFICATE",
    "EDGE_MANAGER_URL",
    "EDGE_API_TOKEN",
    "EDGE_MANAGER_PROJECT_ID",
    "EDGE_MANAGER_DEVICE_ID",
    "NATS_SOURCE",
    "NATS_PORT",
    "NATS_USER",
    "NATS_PASSWORD",
    "INFLUX_HOST",
    "INFLUX_PORT",
    "INFLUX_DB_NAME",
    "INFLUX_USERNAME",
    "INFLUX_PASSWORD",
    "UNS_URL",
    "UNS_USERNAME",
    "UNS_PASSWORD",
    "UNS_VALIDATE_CERTIFICATE",
    "CATALOG_URL",
    "CATALOG_TOKEN",
    "CATALOG_VALIDATE_CERTIFICATE",
    "CATALOG_AGENT_URL",
    "CATALOG_AGENT_USERNAME",
    "CATALOG_AGENT_PASSWORD",
    "CATALOG_AGENT_VALIDATE_CERTIFICATE",
)


_DEFAULT_MODEL_IDS = {
    "anthropic": "claude-sonnet-5-5",
    "gemini": "gemini-3.8-flash",
    "openai": "gpt-6.2-sol",
}


def _model_provider(model_id: str) -> str:
    if model_id.startswith("claude"):
        return "anthropic"
    if model_id.startswith(("gemini", "models/gemini")):
        return "gemini"
    return "openai"


def _get_model_id(provider: str) -> str:
    """Return PREFERRED_MODEL_ID if it belongs to provider, else provider's default."""
    preferred = os.environ.get("PREFERRED_MODEL_ID", "")
    if preferred and _model_provider(preferred) == provider:
        return preferred
    return _DEFAULT_MODEL_IDS.get(provider, _DEFAULT_MODEL_IDS["openai"])


def _gemini_text_step(role: str, text: str) -> dict:
    """Return an Interactions user_input or model_output step holding text."""
    kind = "model_output" if role == "assistant" else "user_input"
    return {"type": kind, "content": [{"type": "text", "text": text}]}


def _apply_gemini_event(turn: dict[int, dict], event) -> list[str]:
    """Fold one Interactions stream event into turn (steps by index).

    Returns the user-visible text the event carried.
    """
    kind = event.event_type
    if kind == "error":
        raise RuntimeError(f"Gemini error: {event.error}")
    if kind == "step.start":
        step = event.step.model_dump(mode="json", exclude_none=True, by_alias=True)
        turn[event.index] = step
        if step.get("type") != "model_output":
            return []
        return [c["text"] for c in step.get("content", []) if c.get("text")]
    if kind == "step.delta":
        step = turn.setdefault(event.index, {})
        delta = event.delta
        if delta.type == "text":
            content = step.setdefault("content", [])
            if content and content[-1].get("type") == "text":
                content[-1]["text"] += delta.text
            else:
                content.append({"type": "text", "text": delta.text})
            return [delta.text]
        if delta.type == "thought_signature":
            step["signature"] = delta.signature
        elif delta.type == "arguments_delta":
            step["_arguments"] = step.get("_arguments", "") + (delta.arguments or "")
        return []
    if kind == "step.stop":
        step = turn.get(event.index, {})
        if "_arguments" in step:
            raw = step.pop("_arguments")
            step["arguments"] = json.loads(raw) if raw else step.get("arguments", {})
    return []


_system_prompt = (
    "You are a helpful assistant for Litmus Edge, an industrial IoT platform. "
    "You have access to tools for querying devices, data streams, tags, and configuration. "
    "Use tools when they are relevant to the user's question. "
    "Respond directly for general questions or conversation that does not require tool use."
)


class MCPClient:
    def __init__(self):
        self.anthropic: AsyncAnthropic | None = None
        self._anthropic_key: str = ""
        self.model_used = None

    @asynccontextmanager
    async def _open_session(self):
        """Open a fresh SSE session using current env credentials."""
        url = os.environ.get("MCP_SSE_URL", "http://localhost:8000/sse")
        headers = {k: v for k in _CREDENTIAL_KEYS if (v := os.environ.get(k, ""))}
        async with AsyncExitStack() as stack:
            transport = await stack.enter_async_context(
                sse_client(url=url, headers=headers)
            )
            read, write = transport
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            yield session

    def _ensure_anthropic(self):
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if self.anthropic is None or key != self._anthropic_key:
            self.anthropic = AsyncAnthropic()
            self._anthropic_key = key

    async def _list_tools(self):
        async with self._open_session() as session:
            response = await session.list_tools()
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.inputSchema,
            }
            for t in response.tools
        ]

    async def _list_resources(self):
        async with self._open_session() as session:
            response = await session.list_resources()
        return [
            {
                "uri": str(r.uri),
                "name": r.name,
                "description": r.description or "",
            }
            for r in response.resources
        ]

    async def process_query_anthropic(
        self, query: str, conversation_history=None, max_tokens: int = 4096
    ) -> str:
        self._ensure_anthropic()
        self.model_used = _anthropic_display_name

        messages = list(conversation_history) if conversation_history else []
        messages.append({"role": "user", "content": query})

        async with self._open_session() as session:
            tools_resp = await session.list_tools()
            converted_tools = cast(
                Iterable[ToolParam],
                [
                    {
                        "name": t.name,
                        "description": t.description,
                        "input_schema": t.inputSchema,
                    }
                    for t in tools_resp.tools
                ],
            )
            final_text = []

            response = await self.anthropic.messages.create(
                model=_get_model_id("anthropic"),
                max_tokens=max_tokens,
                system=_system_prompt,
                messages=cast(Iterable[MessageParam], messages),
                tools=converted_tools,
            )

            while True:
                text_parts = []
                tool_uses = []

                for block in response.content:
                    if block.type == "text":
                        text_parts.append(block.text)
                    elif block.type == "tool_use":
                        tool_uses.append(block)

                if text_parts:
                    final_text.extend(text_parts)

                if response.stop_reason != "tool_use" or not tool_uses:
                    break

                messages.append({"role": "assistant", "content": response.content})
                tool_results = []
                for block in tool_uses:
                    tool_args = dict(block.input) if block.input else {}
                    result = await session.call_tool(block.name, tool_args)
                    result_text = "\n".join(
                        rc.text for rc in result.content if hasattr(rc, "text")
                    )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": result_text,
                        }
                    )

                messages.append({"role": "user", "content": tool_results})

                response = await self.anthropic.messages.create(
                    model=_get_model_id("anthropic"),
                    max_tokens=max_tokens,
                    messages=cast(Iterable[MessageParam], messages),
                    tools=converted_tools,
                )

        return "\n".join(final_text)

    async def process_streaming_query(
        self, query: str, conversation_history=None, max_tokens: int = 4096
    ):
        """
        Stream a response, properly handling tool calls mid-stream.

        Yields plain text chunks. Tool-call events are yielded as the
        sentinel line  \\n[Tool: <name>]\\n  so the client can style them.
        """
        self._ensure_anthropic()
        self.model_used = _anthropic_display_name

        messages = list(conversation_history) if conversation_history else []
        messages.append({"role": "user", "content": query})

        async with self._open_session() as session:
            tools_resp = await session.list_tools()
            available_tools = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.inputSchema,
                }
                for t in tools_resp.tools
            ]

            while True:
                async with self.anthropic.messages.stream(
                    model=_get_model_id("anthropic"),
                    max_tokens=max_tokens,
                    system=_system_prompt,
                    messages=cast(Iterable[MessageParam], messages),
                    tools=cast(Iterable[ToolParam], available_tools),
                ) as stream:
                    async for text in stream.text_stream:
                        yield text

                    final = await stream.get_final_message()

                if final.stop_reason != "tool_use":
                    break

                messages.append({"role": "assistant", "content": final.content})
                tool_results = []
                for block in final.content:
                    if block.type == "tool_use":
                        yield f"\n[Tool: {block.name}]\n"
                        tool_args = dict(block.input) if block.input else {}
                        result = await session.call_tool(block.name, tool_args)
                        result_text = "\n".join(
                            rc.text for rc in result.content if hasattr(rc, "text")
                        )
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": result_text,
                            }
                        )

                messages.append({"role": "user", "content": tool_results})
                # Loop: stream the follow-up response after tool results

    async def process_streaming_query_gemini(
        self, query: str, conversation_history=None, max_tokens: int = 4096
    ):
        """Stream a Gemini response through the Interactions API, running tool calls.

        Stateless (store=False): the full step timeline is resent each turn, so
        nothing is retained by Google between requests.

        query: the user message. conversation_history: prior user/assistant text turns.
        Yields text chunks and \\n[Tool: <name>]\\n sentinel lines.
        """
        from google import genai

        self.model_used = _gemini_display_name
        client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY", ""))

        steps = [
            _gemini_text_step(msg["role"], msg["content"])
            for msg in conversation_history or []
        ]
        steps.append(_gemini_text_step("user", query))

        async with self._open_session() as session:
            tools_resp = await session.list_tools()
            tools = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.inputSchema,
                }
                for t in tools_resp.tools
            ]

            while True:
                stream = await client.aio.interactions.create(
                    model=_get_model_id("gemini"),
                    input=steps,
                    system_instruction=_system_prompt,
                    tools=tools,
                    generation_config={"max_output_tokens": max_tokens},
                    store=False,
                    stream=True,
                )
                turn: dict[int, dict] = {}
                async for event in stream:
                    for text in _apply_gemini_event(turn, event):
                        yield text

                new_steps = [turn[i] for i in sorted(turn)]
                steps.extend(new_steps)
                calls = [s for s in new_steps if s.get("type") == "function_call"]
                if not calls:
                    break

                for call in calls:
                    yield f"\n[Tool: {call['name']}]\n"
                    result = await session.call_tool(
                        call["name"], call.get("arguments") or {}
                    )
                    steps.append(
                        {
                            "type": "function_result",
                            "call_id": call["id"],
                            "name": call["name"],
                            "result": "\n".join(
                                rc.text for rc in result.content if hasattr(rc, "text")
                            ),
                            "is_error": bool(result.isError),
                        }
                    )

    async def cleanup(self):
        pass  # No persistent resources; kept for interface compatibility

    async def process_query_with_openai_agent(
        self, query: str, conversation_history=None
    ):
        messages = list(conversation_history) if conversation_history else []
        messages.append({"role": "user", "content": query})

        url = os.environ.get("MCP_SSE_URL", "http://localhost:8000/sse")
        headers = {k: v for k in _CREDENTIAL_KEYS if (v := os.environ.get(k, ""))}

        timeout_s = _read_client_session_timeout()

        async with MCPServerSse(
            name="SseServer",
            params={"url": url, "headers": headers},
            client_session_timeout_seconds=timeout_s,
        ) as server:
            trace_id = gen_trace_id()
            with trace(workflow_name="SseServer", trace_id=trace_id):
                agent = Agent(
                    name="Assistant",
                    instructions=_system_prompt,
                    model=_get_model_id("openai"),
                    mcp_servers=[server],
                    model_settings=ModelSettings(tool_choice="auto"),
                )
                result = await Runner.run(starting_agent=agent, input=messages)
                self.model_used = _openai_display_name

        return result
