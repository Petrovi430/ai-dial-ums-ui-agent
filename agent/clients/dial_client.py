import json
import logging
from collections import defaultdict
from typing import Any, AsyncGenerator

from openai import AsyncAzureOpenAI

from agent.clients.stdio_mcp_client import StdioMCPClient
from agent.models.message import Message, Role
from agent.clients.http_mcp_client import HttpMCPClient

logger = logging.getLogger(__name__)


class DialClient:
    """Handles AI model interactions and integrates with MCP client"""

    def __init__(
            self,
            api_key: str,
            endpoint: str,
            model: str,
            tools: list[dict[str, Any]],
            tool_name_client_map: dict[str, HttpMCPClient | StdioMCPClient]
    ):
        # 1. set tools, tool_name_client_map and model
        self.tools = tools
        self.tool_name_client_map = tool_name_client_map
        self.model = model

        # 2. Create AsyncAzureOpenAI as `async_openai`
        self.async_openai = AsyncAzureOpenAI(
            api_key=api_key,
            azure_endpoint=endpoint,
            api_version=""
        )

    async def response(self, messages: list[Message]) -> Message:
        """Non-streaming completion with tool calling support"""
        # 1. Create chat completions request
        response = await self.async_openai.chat.completions.create(
            model=self.model,
            messages=[msg.to_dict() for msg in messages],
            tools=self.tools,
            temperature=0.0,
            stream=False
        )

        # 2. Create message `ai_message`
        ai_message = Message(
            role=Role.ASSISTANT,
            content=response.choices[0].message.content
        )

        # 3. Check if message contains tool_calls, if yes, then add them as tool_calls
        if response.choices[0].message.tool_calls:
            ai_message.tool_calls = [
                {
                    "id": tool_call.id,
                    "type": tool_call.type,
                    "function": {
                        "name": tool_call.function.name,
                        "arguments": tool_call.function.arguments
                    }
                }
                for tool_call in response.choices[0].message.tool_calls
            ]

        # 4. If `ai_message` contains tool calls then process them
        if ai_message.tool_calls:
            # add `ai_message` to messages
            messages.append(ai_message)
            # call `_call_tools(ai_message, messages)`
            await self._call_tools(ai_message, messages)
            # make recursive call with messages to process further
            return await self.response(messages)

        # 5. return ai_message
        return ai_message

    async def stream_response(self, messages: list[Message]) -> AsyncGenerator[str, None]:
        """
        Streaming completion with tool calling support.
        Yields SSE-formatted chunks.
        """
        # 1. Create chat completions request
        stream = await self.async_openai.chat.completions.create(
            model=self.model,
            messages=[msg.to_dict() for msg in messages],
            tools=self.tools,
            temperature=0.0,
            stream=True
        )

        # 2. Create empty string and assign it to `content_buffer` variable
        content_buffer = ""

        # 3. Create empty array with `tool_deltas` variable name
        tool_deltas = []

        # 4. Make async loop through `stream`
        async for chunk in stream:
            # get delta
            delta = chunk.choices[0].delta

            # if delta contains content
            if delta.content:
                # create dict
                chunk_data = {
                    "choices": [
                        {
                            "delta": {"content": delta.content},
                            "index": 0,
                            "finish_reason": None
                        }
                    ]
                }
                # yield the chunk
                yield f"data: {json.dumps(chunk_data)}\n\n"
                # concat `content_buffer` with `delta.content`
                content_buffer += delta.content

            # if delta has tool calls then extend `tool_deltas` with `delta.tool_calls`
            if delta.tool_calls:
                tool_deltas.extend(delta.tool_calls)

        # 5. If `tool_deltas` are present
        if tool_deltas:
            # collect tool calls with `_collect_tool_calls` method
            tool_calls = self._collect_tool_calls(tool_deltas)
            # create assistant message with collected content and tool calls
            ai_message = Message(
                role=Role.ASSISTANT,
                content=content_buffer if content_buffer else None,
                tool_calls=tool_calls
            )
            # add created assistant message to `messages`
            messages.append(ai_message)
            # call `_call_tools(ai_message, messages)`
            await self._call_tools(ai_message, messages)
            # make recursive call with messages to process further
            async for chunk in self.stream_response(messages):
                yield chunk
            return

        # 6. Add assistant message with collected content
        messages.append(Message(
            role=Role.ASSISTANT,
            content=content_buffer if content_buffer else None
        ))

        # 7. Create final chunk dict
        final_chunk = {
            "choices": [
                {
                    "delta": {},
                    "index": 0,
                    "finish_reason": "stop"
                }
            ]
        }

        # 8. yield final chunk
        yield f"data: {json.dumps(final_chunk)}\n\n"

        # 9. yield DONE
        yield "data: [DONE]\n\n"

    def _collect_tool_calls(self, tool_deltas):
        """Convert streaming tool call deltas to complete tool calls"""
        tool_dict = defaultdict(lambda: {"id": None, "function": {"arguments": "", "name": None}, "type": None})

        for delta in tool_deltas:
            idx = delta.index
            if delta.id: tool_dict[idx]["id"] = delta.id
            if delta.function.name: tool_dict[idx]["function"]["name"] = delta.function.name
            if delta.function.arguments: tool_dict[idx]["function"]["arguments"] += delta.function.arguments
            if delta.type: tool_dict[idx]["type"] = delta.type

        collected_tools = list(tool_dict.values())
        logger.debug(
            "Collected tool calls from deltas",
            extra={"tool_count": len(collected_tools)}
        )
        return collected_tools

    async def _call_tools(self, ai_message: Message, messages: list[Message], silent: bool = False):
        """Execute tool calls using MCP client"""
        # Iterate through ai_message tool_calls
        for tool_call in ai_message.tool_calls:
            # 1. Get tool name from tool call (function.name)
            tool_name = tool_call["function"]["name"]

            # 2. Load tool arguments from tool call (function.arguments) through `json.loads`
            tool_args = json.loads(tool_call["function"]["arguments"])

            # 3. Get MCP client from `tool_name_client_map` via tool name
            mcp_client = self.tool_name_client_map.get(tool_name)

            # 4. If no MCP Client found then create tool message with info in content that such tool is absent
            if not mcp_client:
                tool_message = Message(
                    role=Role.TOOL,
                    content=f"Tool '{tool_name}' is not available",
                    tool_call_id=tool_call["id"]
                )
                messages.append(tool_message)
                continue

            # 5. Make tool call with MCP client (its async!)
            try:
                result = await mcp_client.call_tool(tool_name, tool_args)

                # 6. Add tool message with content with tool execution result to `messages`
                tool_message = Message(
                    role=Role.TOOL,
                    content=str(result),
                    tool_call_id=tool_call["id"]
                )
                messages.append(tool_message)
            except Exception as e:
                logger.error(
                    f"Error calling tool {tool_name}",
                    extra={"error": str(e), "tool_name": tool_name}
                )
                tool_message = Message(
                    role=Role.TOOL,
                    content=f"Error executing tool '{tool_name}': {str(e)}",
                    tool_call_id=tool_call["id"]
                )
                messages.append(tool_message)
