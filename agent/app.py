import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import Optional

import redis.asyncio as redis
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.middleware.cors import CORSMiddleware

from agent.clients.dial_client import DialClient
from agent.clients.http_mcp_client import HttpMCPClient
from agent.clients.stdio_mcp_client import StdioMCPClient
from agent.conversation_manager import ConversationManager
from agent.models.message import Message

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)

conversation_manager: Optional[ConversationManager] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize MCP clients, Redis, and ConversationManager on startup"""
    global conversation_manager

    logger.info("Application startup initiated")

    # 1. Create empty list with dicts with name `tools`
    tools = []

    # 2. Create empty dict with name `tool_name_client_map`
    tool_name_client_map: dict[str, HttpMCPClient | StdioMCPClient] = {}

    # 3. Create HttpMCPClient for UMS MCP
    logger.info("Initializing UMS MCP client")
    ums_client = await HttpMCPClient.create("http://localhost:8005/mcp")

    # 4. Get tools for UMS MCP and add to tools and tool_name_client_map
    ums_tools = await ums_client.get_tools()
    for tool in ums_tools:
        tools.append(tool)
        tool_name_client_map[tool["function"]["name"]] = ums_client
    logger.info(f"Added {len(ums_tools)} tools from UMS MCP")

    # 5. Create HttpMCPClient for Fetch MCP (optional)
    logger.info("Initializing Fetch MCP client")
    try:
        fetch_client = await HttpMCPClient.create("https://remote.mcpservers.org/fetch/mcp")
        fetch_tools = await fetch_client.get_tools()
        for tool in fetch_tools:
            tools.append(tool)
            tool_name_client_map[tool["function"]["name"]] = fetch_client
        logger.info(f"Added {len(fetch_tools)} tools from Fetch MCP")
    except Exception as e:
        logger.warning(f"Failed to initialize Fetch MCP client: {e}")
        logger.warning("Continuing without web fetching functionality.")

    # 6. Create StdioMCPClient for DuckDuckGo (optional - requires Docker)
    logger.info("Initializing DuckDuckGo MCP client")
    try:
        ddg_client = await StdioMCPClient.create("mcp/duckduckgo:latest")
        ddg_tools = await ddg_client.get_tools()
        for tool in ddg_tools:
            tools.append(tool)
            tool_name_client_map[tool["function"]["name"]] = ddg_client
        logger.info(f"Added {len(ddg_tools)} tools from DuckDuckGo MCP")
    except FileNotFoundError as e:
        logger.warning(f"Docker not found on system. Skipping DuckDuckGo MCP client.")
        logger.warning("To enable DuckDuckGo search, please install Docker Desktop for Windows.")
        logger.info("Continuing with available tools (UMS and Fetch)...")
    except Exception as e:
        logger.error(f"Failed to initialize DuckDuckGo MCP client: {e}")
        logger.warning("Continuing without DuckDuckGo search functionality.")

    logger.info(f"Total tools available: {len(tools)}")

    # 7. Initialize DialClient
    logger.info("Initializing DIAL client")
    dial_client = DialClient(
        api_key=os.getenv("DIAL_API_KEY"),
        endpoint="https://ai-proxy.lab.epam.com",
        model="gpt-4o",  # Can also use "claude-3-7-sonnet@20250219"
        tools=tools,
        tool_name_client_map=tool_name_client_map
    )

    # 8. Create Redis client
    logger.info("Initializing Redis client")
    redis_client = redis.Redis(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", "6379")),
        decode_responses=True
    )

    # 9. Ping Redis to check if it's alive
    await redis_client.ping()
    logger.info("Redis connection successful")

    # 10. Create ConversationManager
    conversation_manager = ConversationManager(
        dial_client=dial_client,
        redis_client=redis_client
    )
    logger.info("ConversationManager initialized successfully")

    yield


app = FastAPI(
    lifespan=lifespan
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)


# Request/Response Models
class ChatRequest(BaseModel):
    message: Message
    stream: bool = True


class ChatResponse(BaseModel):
    content: str
    conversation_id: str


class ConversationSummary(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int


class CreateConversationRequest(BaseModel):
    title: str = None


# Endpoints
@app.get("/health")
async def health():
    """Health check endpoint"""
    logger.debug("Health check requested")
    return {
        "status": "healthy",
        "conversation_manager_initialized": conversation_manager is not None
    }


@app.post("/conversations")
async def create_conversation(request: CreateConversationRequest):
    """Create a new conversation"""
    # 1. Check if conversation_manager is present
    if conversation_manager is None:
        raise HTTPException(status_code=503, detail="Service not initialized")

    # 2. Create conversation with title
    return await conversation_manager.create_conversation(request.title or "New Conversation")


@app.get("/conversations")
async def list_conversations():
    """List all conversations sorted by last update time"""
    # 1. Check if conversation_manager is present
    if conversation_manager is None:
        raise HTTPException(status_code=503, detail="Service not initialized")

    # 2. Get conversations list
    conversations = await conversation_manager.list_conversations()

    # 3. Convert dicts to ConversationSummary
    return [ConversationSummary(**conv_dict) for conv_dict in conversations]


@app.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str):
    """Get a specific conversation"""
    # 1. Check if conversation_manager is present
    if conversation_manager is None:
        raise HTTPException(status_code=503, detail="Service not initialized")

    # 2. Get conversation by id
    conversation = await conversation_manager.get_conversation(conversation_id)

    # 3. If no conversation was found then raise HTTPException
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # 4. Return retrieved conversation
    return conversation


@app.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """Delete a conversation"""
    # 1. Check if conversation_manager is present
    if conversation_manager is None:
        raise HTTPException(status_code=503, detail="Service not initialized")

    # 2. Delete conversation by id
    deleted = await conversation_manager.delete_conversation(conversation_id)

    # 3. If no conversation was deleted then raise HTTPException
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")

    # 4. Return success message
    return {"message": "Conversation deleted successfully"}


@app.post("/conversations/{conversation_id}/chat")
async def chat(conversation_id: str, request: ChatRequest):
    """
    Chat endpoint that processes messages and returns assistant response.
    Supports both streaming and non-streaming modes.
    Automatically saves conversation state.
    """
    # 1. Check if conversation_manager is present
    if conversation_manager is None:
        raise HTTPException(status_code=503, detail="Service not initialized")

    # 2. Call chat of conversation_manager
    result = await conversation_manager.chat(
        user_message=request.message,
        conversation_id=conversation_id,
        stream=request.stream
    )

    # 3. Return StreamingResponse or ChatResponse based on stream flag
    if request.stream:
        return StreamingResponse(result, media_type="text/event-stream")
    else:
        return ChatResponse(**result)


if __name__ == "__main__":
    import uvicorn

    logger.info("Starting UMS Agent server")
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8011,
        log_level="debug"
    )
