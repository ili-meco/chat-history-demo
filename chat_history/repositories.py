"""Durable repository implementations for ADLS/OneLake and Cosmos DB."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any

from azure.core.exceptions import ResourceNotFoundError
from azure.cosmos.aio import CosmosClient
from azure.storage.filedatalake import ContentSettings
from azure.storage.filedatalake.aio import DataLakeServiceClient

from .persistence import (
    ConversationNotFoundError,
    ConversationRecord,
    ConversationRepository,
    FeedbackRecord,
    InvalidFeedbackTargetError,
    MessageRecord,
    MessageRole,
    utc_now,
)


def _required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _user_key(user_id: str) -> str:
    # The hash is a deterministic path-safe folder name that avoids exposing the
    # raw Entra object ID in ADLS/OneLake paths. It is not an authorization check.
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()


class DataLakeConversationRepository(ConversationRepository):
    def __init__(
        self,
        service_client: DataLakeServiceClient,
        file_system_name: str,
        root_path: str = "chat",
    ) -> None:
        self._file_system = service_client.get_file_system_client(file_system_name)
        self._root_path = root_path.strip("/")

    async def create_conversation(self, user_id: str, title: str) -> ConversationRecord:
        conversation = ConversationRecord(user_id=user_id, title=title)
        await self._write_metadata(conversation)
        return conversation

    async def list_conversations(self, user_id: str) -> list[ConversationRecord]:
        # Each user has a separate lightweight index folder for history navigation.
        prefix = f"{self._root_path}/{_user_key(user_id)}/index"
        conversations: list[ConversationRecord] = []
        try:
            async for path in self._file_system.get_paths(path=prefix):
                if path.is_directory or not path.name.endswith(".json"):
                    continue
                conversation = ConversationRecord.model_validate(
                    await self._read_json(path.name)
                )
                if conversation.user_id == user_id:
                    conversations.append(conversation)
        except ResourceNotFoundError:
            return []
        return sorted(conversations, key=lambda item: item.updated_at, reverse=True)

    async def get_conversation(
        self, user_id: str, conversation_id: str
    ) -> ConversationRecord:
        # Both IDs select the record: user_id chooses the owner's folder and
        # conversation_id chooses one conversation inside that folder.
        metadata_path = self._metadata_path(user_id, conversation_id)
        try:
            conversation = ConversationRecord.model_validate(
                await self._read_json(metadata_path)
            )
        except ResourceNotFoundError as exc:
            raise ConversationNotFoundError(conversation_id) from exc
        # Verify the stored owner too; a crafted conversation ID cannot cross users.
        if conversation.user_id != user_id:
            raise ConversationNotFoundError(conversation_id)

        message_prefix = f"{self._conversation_path(user_id, conversation_id)}/messages"
        messages: list[MessageRecord] = []
        try:
            async for path in self._file_system.get_paths(path=message_prefix):
                if path.is_directory or not path.name.endswith(".json"):
                    continue
                messages.append(
                    MessageRecord.model_validate(await self._read_json(path.name))
                )
        except ResourceNotFoundError:
            pass

        for message in messages:
            if message.role != "assistant":
                continue
            feedback_path = (
                f"{self._conversation_path(user_id, conversation_id)}"
                f"/feedback/{message.message_id}.json"
            )
            try:
                message.feedback = FeedbackRecord.model_validate(
                    await self._read_json(feedback_path)
                )
            except ResourceNotFoundError:
                pass

        conversation.messages = sorted(messages, key=lambda item: item.created_at)
        return conversation

    async def add_message(
        self,
        user_id: str,
        conversation_id: str,
        role: MessageRole,
        content: str,
        foundry_response_id: str | None = None,
    ) -> MessageRecord:
        conversation = await self.get_conversation(user_id, conversation_id)
        message = MessageRecord(
            conversation_id=conversation_id,
            role=role,
            content=content,
            foundry_response_id=foundry_response_id,
        )
        # Timestamp keeps directory listings chronological; the message UUID keeps
        # two messages created at nearly the same instant from colliding.
        timestamp = message.created_at.strftime("%Y%m%dT%H%M%S%fZ")
        message_path = (
            f"{self._conversation_path(user_id, conversation_id)}"
            f"/messages/{timestamp}_{message.message_id}.json"
        )
        await self._write_json(message_path, message.model_dump(mode="json"))
        conversation.updated_at = message.created_at
        await self._write_metadata(conversation)
        return message

    async def set_feedback(
        self,
        user_id: str,
        conversation_id: str,
        message_id: str,
        helpful: bool,
        comment: str | None = None,
    ) -> FeedbackRecord:
        conversation = await self.get_conversation(user_id, conversation_id)
        message = next(
            (item for item in conversation.messages if item.message_id == message_id),
            None,
        )
        if message is None or message.role != "assistant":
            raise InvalidFeedbackTargetError(
                "Feedback can only target an assistant message in the conversation."
            )

        now = utc_now()
        # One deterministic feedback ID per message makes later votes update the
        # existing feedback record instead of creating duplicates.
        feedback = FeedbackRecord(
            feedback_id=f"feedback-{message_id}",
            conversation_id=conversation_id,
            message_id=message_id,
            helpful=helpful,
            comment=comment,
            created_at=message.feedback.created_at if message.feedback else now,
            updated_at=now,
        )
        feedback_path = (
            f"{self._conversation_path(user_id, conversation_id)}"
            f"/feedback/{message_id}.json"
        )
        await self._write_json(feedback_path, feedback.model_dump(mode="json"))
        conversation.updated_at = now
        await self._write_metadata(conversation)
        return feedback

    async def delete_conversation(self, user_id: str, conversation_id: str) -> None:
        await self.get_conversation(user_id, conversation_id)
        prefix = self._conversation_path(user_id, conversation_id)
        async for path in self._file_system.get_paths(path=prefix):
            if not path.is_directory:
                await self._file_system.delete_file(path.name)
        await self._file_system.delete_file(self._index_path(user_id, conversation_id))

    async def _write_metadata(self, conversation: ConversationRecord) -> None:
        # Store metadata in the conversation folder and duplicate it in the user's
        # index folder so listing history does not scan every message file.
        payload = conversation.model_dump(mode="json", exclude={"messages"})
        await self._write_json(
            self._metadata_path(conversation.user_id, conversation.conversation_id),
            payload,
        )
        await self._write_json(
            self._index_path(conversation.user_id, conversation.conversation_id),
            payload,
        )

    async def _read_json(self, path: str) -> dict[str, Any]:
        downloader = await self._file_system.get_file_client(path).download_file()
        return json.loads((await downloader.readall()).decode("utf-8"))

    async def _write_json(self, path: str, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
        await self._file_system.get_file_client(path).upload_data(
            data,
            overwrite=True,
            content_settings=ContentSettings(content_type="application/json"),
        )

    def _conversation_path(self, user_id: str, conversation_id: str) -> str:
        # Layout: <root>/<hashed-user>/conversations/<conversation-uuid>.
        return (
            f"{self._root_path}/{_user_key(user_id)}"
            f"/conversations/{conversation_id}"
        )

    def _metadata_path(self, user_id: str, conversation_id: str) -> str:
        return f"{self._conversation_path(user_id, conversation_id)}/conversation.json"

    def _index_path(self, user_id: str, conversation_id: str) -> str:
        return (
            f"{self._root_path}/{_user_key(user_id)}/index/{conversation_id}.json"
        )


class CosmosConversationRepository(ConversationRepository):
    def __init__(
        self,
        client: CosmosClient,
        database_name: str,
        container_name: str,
    ) -> None:
        self._container = client.get_database_client(database_name).get_container_client(
            container_name
        )

    async def create_conversation(self, user_id: str, title: str) -> ConversationRecord:
        conversation = ConversationRecord(user_id=user_id, title=title)
        await self._container.create_item(self._conversation_item(conversation))
        return conversation

    async def list_conversations(self, user_id: str) -> list[ConversationRecord]:
        query = "SELECT * FROM c WHERE c.type = 'conversation' ORDER BY c.updatedAt DESC"
        # user_id is the Cosmos partition key, so this query cannot leave the
        # current user's logical partition.
        items = self._container.query_items(
            query=query,
            partition_key=user_id,
        )
        return [self._conversation_from_item(item) async for item in items]

    async def get_conversation(
        self, user_id: str, conversation_id: str
    ) -> ConversationRecord:
        try:
            # The conversation UUID is the Cosmos item ID; user_id is the partition
            # key. Cosmos requires both values for this point read.
            item = await self._container.read_item(
                item=conversation_id,
                partition_key=user_id,
            )
        except ResourceNotFoundError as exc:
            raise ConversationNotFoundError(conversation_id) from exc
        if item.get("type") != "conversation":
            raise ConversationNotFoundError(conversation_id)

        conversation = self._conversation_from_item(item)
        # Multi-item storage links messages and feedback through conversationId,
        # while the partition key still enforces the current user's boundary.
        query = "SELECT * FROM c WHERE c.conversationId = @conversationId AND c.type != 'conversation'"
        records = self._container.query_items(
            query=query,
            parameters=[{"name": "@conversationId", "value": conversation_id}],
            partition_key=user_id,
        )
        messages: dict[str, MessageRecord] = {}
        feedback_records: dict[str, FeedbackRecord] = {}
        async for record in records:
            if record.get("type") == "message":
                message = self._message_from_item(record)
                messages[message.message_id] = message
            elif record.get("type") == "feedback":
                feedback = self._feedback_from_item(record)
                feedback_records[feedback.message_id] = feedback
        for message_id, feedback in feedback_records.items():
            if message_id in messages:
                messages[message_id].feedback = feedback
        conversation.messages = sorted(messages.values(), key=lambda item: item.created_at)
        return conversation

    async def add_message(
        self,
        user_id: str,
        conversation_id: str,
        role: MessageRole,
        content: str,
        foundry_response_id: str | None = None,
    ) -> MessageRecord:
        await self.get_conversation(user_id, conversation_id)
        message = MessageRecord(
            conversation_id=conversation_id,
            role=role,
            content=content,
            foundry_response_id=foundry_response_id,
        )
        await self._container.create_item(self._message_item(user_id, message))
        await self._touch_conversation(user_id, conversation_id, message.created_at)
        return message

    async def set_feedback(
        self,
        user_id: str,
        conversation_id: str,
        message_id: str,
        helpful: bool,
        comment: str | None = None,
    ) -> FeedbackRecord:
        conversation = await self.get_conversation(user_id, conversation_id)
        message = next(
            (item for item in conversation.messages if item.message_id == message_id),
            None,
        )
        if message is None or message.role != "assistant":
            raise InvalidFeedbackTargetError(
                "Feedback can only target an assistant message in the conversation."
            )
        now = utc_now()
        feedback = FeedbackRecord(
            feedback_id=f"feedback-{message_id}",
            conversation_id=conversation_id,
            message_id=message_id,
            helpful=helpful,
            comment=comment,
            created_at=message.feedback.created_at if message.feedback else now,
            updated_at=now,
        )
        await self._container.upsert_item(self._feedback_item(user_id, feedback))
        await self._touch_conversation(user_id, conversation_id, now)
        return feedback

    async def delete_conversation(self, user_id: str, conversation_id: str) -> None:
        await self.get_conversation(user_id, conversation_id)
        query = "SELECT c.id FROM c WHERE c.conversationId = @conversationId"
        records = self._container.query_items(
            query=query,
            parameters=[{"name": "@conversationId", "value": conversation_id}],
            partition_key=user_id,
        )
        async for record in records:
            await self._container.delete_item(record["id"], partition_key=user_id)
        await self._container.delete_item(conversation_id, partition_key=user_id)

    async def _touch_conversation(
        self, user_id: str, conversation_id: str, updated_at: datetime
    ) -> None:
        await self._container.patch_item(
            item=conversation_id,
            partition_key=user_id,
            patch_operations=[
                {
                    "op": "replace",
                    "path": "/updatedAt",
                    "value": updated_at.isoformat(),
                }
            ],
        )

    @staticmethod
    def _conversation_item(conversation: ConversationRecord) -> dict[str, Any]:
        return {
            "id": conversation.conversation_id,
            "type": "conversation",
            "conversationId": conversation.conversation_id,
            "userId": conversation.user_id,
            "title": conversation.title,
            "status": conversation.status,
            "createdAt": conversation.created_at.isoformat(),
            "updatedAt": conversation.updated_at.isoformat(),
            "schemaVersion": conversation.schema_version,
        }

    @staticmethod
    def _message_item(user_id: str, message: MessageRecord) -> dict[str, Any]:
        return {
            # messageId is the physical item ID; conversationId is its parent link.
            "id": message.message_id,
            "type": "message",
            "conversationId": message.conversation_id,
            "userId": user_id,
            "messageId": message.message_id,
            "role": message.role,
            "content": message.content,
            "createdAt": message.created_at.isoformat(),
            "foundryResponseId": message.foundry_response_id,
        }

    @staticmethod
    def _feedback_item(user_id: str, feedback: FeedbackRecord) -> dict[str, Any]:
        return {
            "id": feedback.feedback_id,
            "type": "feedback",
            "conversationId": feedback.conversation_id,
            "userId": user_id,
            "feedbackId": feedback.feedback_id,
            "messageId": feedback.message_id,
            "helpful": feedback.helpful,
            "comment": feedback.comment,
            "createdAt": feedback.created_at.isoformat(),
            "updatedAt": feedback.updated_at.isoformat(),
        }

    @staticmethod
    def _conversation_from_item(item: dict[str, Any]) -> ConversationRecord:
        return ConversationRecord(
            conversation_id=item["conversationId"],
            user_id=item["userId"],
            title=item["title"],
            status=item["status"],
            created_at=item["createdAt"],
            updated_at=item["updatedAt"],
            schema_version=item.get("schemaVersion", 1),
        )

    @staticmethod
    def _message_from_item(item: dict[str, Any]) -> MessageRecord:
        return MessageRecord(
            message_id=item["messageId"],
            conversation_id=item["conversationId"],
            role=item["role"],
            content=item["content"],
            created_at=item["createdAt"],
            foundry_response_id=item.get("foundryResponseId"),
        )

    @staticmethod
    def _feedback_from_item(item: dict[str, Any]) -> FeedbackRecord:
        return FeedbackRecord(
            feedback_id=item["feedbackId"],
            conversation_id=item["conversationId"],
            message_id=item["messageId"],
            helpful=item["helpful"],
            comment=item.get("comment"),
            created_at=item["createdAt"],
            updated_at=item["updatedAt"],
        )


class CosmosSingleDocumentConversationRepository(ConversationRepository):
    """Stores one conversation and all of its messages in one Cosmos item."""

    def __init__(
        self,
        client: CosmosClient,
        database_name: str,
        container_name: str,
    ) -> None:
        self._container = client.get_database_client(database_name).get_container_client(
            container_name
        )

    async def create_conversation(self, user_id: str, title: str) -> ConversationRecord:
        conversation = ConversationRecord(user_id=user_id, title=title)
        await self._container.create_item(self._conversation_item(conversation))
        return conversation

    async def list_conversations(self, user_id: str) -> list[ConversationRecord]:
        query = "SELECT * FROM c WHERE c.type = 'conversation' ORDER BY c.updatedAt DESC"
        items = self._container.query_items(query=query, partition_key=user_id)
        conversations: list[ConversationRecord] = []
        async for item in items:
            conversation = ConversationRecord.model_validate(item)
            conversation.messages = []
            conversations.append(conversation)
        return conversations

    async def get_conversation(
        self, user_id: str, conversation_id: str
    ) -> ConversationRecord:
        try:
            # As in the multi-item model, both the item UUID and user partition key
            # are required. The stored userId check adds a second ownership guard.
            item = await self._container.read_item(
                item=conversation_id,
                partition_key=user_id,
            )
        except ResourceNotFoundError as exc:
            raise ConversationNotFoundError(conversation_id) from exc
        if item.get("type") != "conversation" or item.get("userId") != user_id:
            raise ConversationNotFoundError(conversation_id)
        return ConversationRecord.model_validate(item)

    async def add_message(
        self,
        user_id: str,
        conversation_id: str,
        role: MessageRole,
        content: str,
        foundry_response_id: str | None = None,
    ) -> MessageRecord:
        conversation = await self.get_conversation(user_id, conversation_id)
        message = MessageRecord(
            conversation_id=conversation_id,
            role=role,
            content=content,
            foundry_response_id=foundry_response_id,
        )
        conversation.messages.append(message)
        conversation.updated_at = message.created_at
        await self._replace_conversation(conversation)
        return message

    async def set_feedback(
        self,
        user_id: str,
        conversation_id: str,
        message_id: str,
        helpful: bool,
        comment: str | None = None,
    ) -> FeedbackRecord:
        conversation = await self.get_conversation(user_id, conversation_id)
        message = next(
            (item for item in conversation.messages if item.message_id == message_id),
            None,
        )
        if message is None or message.role != "assistant":
            raise InvalidFeedbackTargetError(
                "Feedback can only target an assistant message in the conversation."
            )
        now = utc_now()
        feedback = FeedbackRecord(
            feedback_id=f"feedback-{message_id}",
            conversation_id=conversation_id,
            message_id=message_id,
            helpful=helpful,
            comment=comment,
            created_at=message.feedback.created_at if message.feedback else now,
            updated_at=now,
        )
        message.feedback = feedback
        conversation.updated_at = now
        await self._replace_conversation(conversation)
        return feedback

    async def delete_conversation(self, user_id: str, conversation_id: str) -> None:
        await self.get_conversation(user_id, conversation_id)
        await self._container.delete_item(conversation_id, partition_key=user_id)

    async def _replace_conversation(self, conversation: ConversationRecord) -> None:
        # Adding a message or feedback rewrites this one aggregate document.
        await self._container.replace_item(
            item=conversation.conversation_id,
            body=self._conversation_item(conversation),
        )

    @staticmethod
    def _conversation_item(conversation: ConversationRecord) -> dict[str, Any]:
        return {
            "id": conversation.conversation_id,
            "type": "conversation",
            **conversation.model_dump(mode="json", by_alias=True),
        }


def create_data_lake_repository(
    credential: Any,
    account_url: str | None = None,
    file_system_name: str | None = None,
    root_path: str | None = None,
) -> DataLakeConversationRepository:
    service_client = DataLakeServiceClient(
        account_url=account_url or _required_env("DATA_LAKE_ACCOUNT_URL"),
        credential=credential,
    )
    return DataLakeConversationRepository(
        service_client=service_client,
        file_system_name=file_system_name or _required_env("DATA_LAKE_FILE_SYSTEM"),
        root_path=root_path or os.getenv("DATA_LAKE_ROOT_PATH", "chat"),
    )


def create_cosmos_repository(credential: Any) -> CosmosConversationRepository:
    client = CosmosClient(
        url=_required_env("COSMOS_ENDPOINT"),
        credential=credential,
    )
    return CosmosConversationRepository(
        client=client,
        database_name=os.getenv("COSMOS_DATABASE", "governance-chat"),
        container_name=os.getenv("COSMOS_CONTAINER", "conversations"),
    )


def create_cosmos_single_document_repository(
    credential: Any,
) -> CosmosSingleDocumentConversationRepository:
    client = CosmosClient(
        url=_required_env("COSMOS_ENDPOINT"),
        credential=credential,
    )
    return CosmosSingleDocumentConversationRepository(
        client=client,
        database_name=os.getenv("COSMOS_DATABASE", "governance-chat"),
        container_name=os.getenv("COSMOS_CONTAINER", "conversation-documents"),
    )
