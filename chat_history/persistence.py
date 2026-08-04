"""Backend-neutral chat records and the repository ownership contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


MessageRole = Literal["user", "assistant"]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_camel(value: str) -> str:
    first, *rest = value.split("_")
    return first + "".join(part.title() for part in rest)


class PersistenceModel(BaseModel):
    model_config = ConfigDict(alias_generator=_to_camel, populate_by_name=True)


class FeedbackRecord(PersistenceModel):
    # default_factory runs for each new record, so separately created feedback
    # records never share an ID. Repositories may instead use feedback-<message_id>
    # when they need one stable feedback record per assistant message.
    feedback_id: str = Field(default_factory=lambda: str(uuid4()))
    # These foreign-key-style IDs keep feedback attached to one message in one chat.
    conversation_id: str
    message_id: str
    helpful: bool
    comment: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class MessageRecord(PersistenceModel):
    # A UUID identifies this turn independently from its parent conversation.
    message_id: str = Field(default_factory=lambda: str(uuid4()))
    # Every message carries its parent ID so storage backends can reconstruct a chat.
    conversation_id: str
    role: MessageRole
    content: str
    created_at: datetime = Field(default_factory=utc_now)
    foundry_response_id: str | None = None
    feedback: FeedbackRecord | None = None


class ConversationRecord(PersistenceModel):
    # Creating a ConversationRecord without an ID generates a new UUID4. The same
    # value is returned to the browser and used in subsequent API route URLs.
    conversation_id: str = Field(default_factory=lambda: str(uuid4()))
    # user_id is the ownership boundary; conversation_id alone never grants access.
    user_id: str
    title: str
    status: Literal["active", "completed"] = "active"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    schema_version: int = 1
    messages: list[MessageRecord] = Field(default_factory=list)


class ConversationNotFoundError(LookupError):
    pass


class InvalidFeedbackTargetError(ValueError):
    pass


class ConversationRepository(ABC):
    @abstractmethod
    async def create_conversation(self, user_id: str, title: str) -> ConversationRecord:
        raise NotImplementedError

    @abstractmethod
    async def list_conversations(self, user_id: str) -> list[ConversationRecord]:
        raise NotImplementedError

    @abstractmethod
    async def get_conversation(
        self, user_id: str, conversation_id: str
    ) -> ConversationRecord:
        raise NotImplementedError

    @abstractmethod
    async def add_message(
        self,
        user_id: str,
        conversation_id: str,
        role: MessageRole,
        content: str,
        foundry_response_id: str | None = None,
    ) -> MessageRecord:
        raise NotImplementedError

    @abstractmethod
    async def set_feedback(
        self,
        user_id: str,
        conversation_id: str,
        message_id: str,
        helpful: bool,
        comment: str | None = None,
    ) -> FeedbackRecord:
        raise NotImplementedError

    @abstractmethod
    async def delete_conversation(self, user_id: str, conversation_id: str) -> None:
        raise NotImplementedError


class InMemoryConversationRepository(ConversationRepository):
    def __init__(self) -> None:
        self._conversations: dict[str, ConversationRecord] = {}

    async def create_conversation(self, user_id: str, title: str) -> ConversationRecord:
        conversation = ConversationRecord(user_id=user_id, title=title)
        # The generated conversation ID is the dictionary key used for later lookups.
        self._conversations[conversation.conversation_id] = conversation
        return conversation.model_copy(deep=True)

    async def list_conversations(self, user_id: str) -> list[ConversationRecord]:
        conversations = [
            conversation.model_copy(deep=True)
            for conversation in self._conversations.values()
            if conversation.user_id == user_id
        ]
        return sorted(conversations, key=lambda item: item.updated_at, reverse=True)

    async def get_conversation(
        self, user_id: str, conversation_id: str
    ) -> ConversationRecord:
        return self._owned_conversation(user_id, conversation_id).model_copy(deep=True)

    async def add_message(
        self,
        user_id: str,
        conversation_id: str,
        role: MessageRole,
        content: str,
        foundry_response_id: str | None = None,
    ) -> MessageRecord:
        conversation = self._owned_conversation(user_id, conversation_id)
        message = MessageRecord(
            conversation_id=conversation_id,
            role=role,
            content=content,
            foundry_response_id=foundry_response_id,
        )
        conversation.messages.append(message)
        conversation.updated_at = message.created_at
        return message.model_copy(deep=True)

    async def set_feedback(
        self,
        user_id: str,
        conversation_id: str,
        message_id: str,
        helpful: bool,
        comment: str | None = None,
    ) -> FeedbackRecord:
        conversation = self._owned_conversation(user_id, conversation_id)
        message = next(
            (item for item in conversation.messages if item.message_id == message_id),
            None,
        )
        if message is None or message.role != "assistant":
            raise InvalidFeedbackTargetError(
                "Feedback can only target an assistant message in the conversation."
            )

        now = utc_now()
        if message.feedback is None:
            message.feedback = FeedbackRecord(
                feedback_id=f"feedback-{message_id}",
                conversation_id=conversation_id,
                message_id=message_id,
                helpful=helpful,
                comment=comment,
                created_at=now,
                updated_at=now,
            )
        else:
            message.feedback.helpful = helpful
            message.feedback.comment = comment
            message.feedback.updated_at = now

        conversation.updated_at = now
        return message.feedback.model_copy(deep=True)

    async def delete_conversation(self, user_id: str, conversation_id: str) -> None:
        self._owned_conversation(user_id, conversation_id)
        del self._conversations[conversation_id]

    def _owned_conversation(
        self, user_id: str, conversation_id: str
    ) -> ConversationRecord:
        # A route-selected conversation is valid only when it exists and belongs to
        # the current user. Returning the same 404-style error hides other users' IDs.
        conversation = self._conversations.get(conversation_id)
        if conversation is None or conversation.user_id != user_id:
            raise ConversationNotFoundError(conversation_id)
        return conversation
