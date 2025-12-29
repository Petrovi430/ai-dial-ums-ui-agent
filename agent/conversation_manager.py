import json
import logging
import os
import uuid
from datetime import datetime, UTC
from typing import Optional, AsyncGenerator

import redis.asyncio as redis

from agent.clients.dial_client import DialClient
from agent.models.message import Message, Role
from agent.prompts import SYSTEM_PROMPT

logger = logging.getLogger(__name__)

CONVERSATION_PREFIX = "conversation:"
CONVERSATION_LIST_KEY = "conversations:list"


class ConversationManager:
    """Manages conversation lifecycle including AI interactions and persistence"""

    def __init__(self, dial_client: DialClient, redis_client: redis.Redis):
        self.dial_client = dial_client
        self.redis = redis_client
        logger.info("ConversationManager initialized")

    async def create_conversation(self, title: str) -> dict:
        """Create a new conversation"""
        # 1. Create conversation id
        conversation_id = str(uuid.uuid4())

        # 2. Create current datetime
        current_time = datetime.now(UTC).isoformat()

        # 3. Create conversation dict
        conversation = {
            "id": conversation_id,
            "title": title,
            "messages": [],
            "created_at": current_time,
            "updated_at": current_time
        }

        # 4. Set conversation in redis
        await self.redis.set(
            f"{CONVERSATION_PREFIX}{conversation_id}",
            json.dumps(conversation)
        )

        # 5. Add conversation to sorted set
        await self.redis.zadd(
            CONVERSATION_LIST_KEY,
            {conversation_id: datetime.now(UTC).timestamp()}
        )

        # 6. Log the conversation info
        logger.info(f"Created conversation {conversation_id} with title '{title}'")

        # 7. Return conversation
        return conversation

    async def list_conversations(self) -> list[dict]:
        """List all conversations sorted by last update time"""
        # 1. Get conversation_ids
        conversation_ids = await self.redis.zrevrange(CONVERSATION_LIST_KEY, 0, -1)

        # 2. Create empty list as conversations
        conversations = []

        # 3. Iterate through conversation_ids
        for conversation_id in conversation_ids:
            # Get conversation from redis
            conversation_data = await self.redis.get(f"{CONVERSATION_PREFIX}{conversation_id}")

            # If conversation is present
            if conversation_data:
                # Load it with json
                conv = json.loads(conversation_data)

                # Add to conversations list
                conversations.append({
                    "id": conv["id"],
                    "title": conv["title"],
                    "created_at": conv["created_at"],
                    "updated_at": conv["updated_at"],
                    "message_count": len(conv["messages"])
                })

        # 4. Return conversations
        return conversations

    async def get_conversation(self, conversation_id: str) -> Optional[dict]:
        """Get a specific conversation"""
        # 1. Get conversation from redis
        conversation_data = await self.redis.get(f"{CONVERSATION_PREFIX}{conversation_id}")

        # 2. If nothing found then return None
        if not conversation_data:
            return None

        # 3. Load it with json
        conversation = json.loads(conversation_data)

        # 4. Return conversation
        return conversation

    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation"""
        # 1. Call delete conversation in redis
        deleted_count = await self.redis.delete(f"{CONVERSATION_PREFIX}{conversation_id}")

        # Also remove from sorted set
        await self.redis.zrem(CONVERSATION_LIST_KEY, conversation_id)

        # 2. If nothing was deleted then return False, otherwise True
        if deleted_count == 0:
            return False

        logger.info(f"Deleted conversation {conversation_id}")
        return True

    async def chat(
            self,
            user_message: Message,
            conversation_id: str,
            stream: bool = False
    ):
        """
        Process chat messages and return AI response.
        Automatically saves conversation state.
        """
        # 1. Log request
        logger.info(f"Processing chat request for conversation {conversation_id}, stream={stream}")

        # 2. Get conversation
        conversation = await self.get_conversation(conversation_id)

        # 3. Raise an error if conversation not found
        if not conversation:
            raise ValueError(f"Conversation {conversation_id} not found")

        # 4. Get messages from conversation and create Message objects
        messages = [Message(**msg_data) for msg_data in conversation["messages"]]

        # 5. If messages array is empty, add system prompt as 1st message
        if not messages:
            system_message = Message(role=Role.SYSTEM, content=SYSTEM_PROMPT)
            messages.append(system_message)

        # 6. Add user_message to messages array
        messages.append(user_message)

        # 7. If stream is true then call _stream_chat, otherwise call _non_stream_chat
        if stream:
            return self._stream_chat(conversation_id, messages)
        else:
            return await self._non_stream_chat(conversation_id, messages)

    async def _stream_chat(
            self,
            conversation_id: str,
            messages: list[Message],
    ) -> AsyncGenerator[str, None]:
        """Handle streaming chat with automatic saving"""
        # 1. Send conversation_id first
        yield f"data: {json.dumps({'conversation_id': conversation_id})}\n\n"

        # 2. Stream the response - messages will be modified by dial_client
        async for chunk in self.dial_client.stream_response(messages):
            yield chunk

        # 3. Save conversation
        await self._save_conversation_messages(conversation_id, messages)

    async def _non_stream_chat(
            self,
            conversation_id: str,
            messages: list[Message],
    ) -> dict:
        """Handle non-streaming chat"""
        # 1. Call dial_client.response
        ai_message = await self.dial_client.response(messages)

        # 2. Save conversation
        await self._save_conversation_messages(conversation_id, messages)

        # 3. Return dict
        return {
            "content": ai_message.content or '',
            "conversation_id": conversation_id
        }

    async def _save_conversation_messages(
            self,
            conversation_id: str,
            messages: list[Message]
    ):
        """Save or update conversation messages"""
        # 1. Get conversation from redis
        conversation_data = await self.redis.get(f"{CONVERSATION_PREFIX}{conversation_id}")

        # 2. Load it with json as conversation
        conversation = json.loads(conversation_data)

        # 3. Create list with messages dicts and set conversation 'messages'
        conversation["messages"] = [msg.model_dump() for msg in messages]

        # 4. Update updated_at time
        conversation["updated_at"] = datetime.now(UTC).isoformat()

        # 5. Save it with _save_conversation method
        await self._save_conversation(conversation)

    async def _save_conversation(self, conversation: dict):
        """Internal method to persist conversation to Redis"""
        # 1. Get conversation id
        conversation_id = conversation["id"]

        # 2. Call redis set
        await self.redis.set(
            f"{CONVERSATION_PREFIX}{conversation_id}",
            json.dumps(conversation)
        )

        # 3. Call redis zadd
        await self.redis.zadd(
            CONVERSATION_LIST_KEY,
            {conversation_id: datetime.now(UTC).timestamp()}
        )
