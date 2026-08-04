"""HTTP API and browser host for creating, reopening, and continuing chats."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from aiohttp import web
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

from ..agents import (
    create_assessment_agent,
    create_foundry_client,
    create_intake_agent,
)
from ..auth import create_fabric_credential, create_runtime_credential
from ..schemas import GovernanceWorkflowResult
from ..workflow import run_assessment, run_intake_conversation_turn
from .persistence import (
    ConversationNotFoundError,
    ConversationRepository,
    InMemoryConversationRepository,
    InvalidFeedbackTargetError,
)
from .repositories import (
    create_cosmos_repository,
    create_cosmos_single_document_repository,
    create_data_lake_repository,
)


APP_ROOT = Path(__file__).resolve().parent
REPOSITORY_KEY = web.AppKey("repository", ConversationRepository)
INTAKE_AGENT_KEY = web.AppKey("intake_agent", Any)
ASSESSMENT_AGENT_KEY = web.AppKey("assessment_agent", Any)
CREDENTIAL_KEY = web.AppKey("credential", Any)
BACKEND_KEY = web.AppKey("backend", str)


class CreateConversationRequest(BaseModel):
    title: str = "New governance intake"


class AddMessageRequest(BaseModel):
    content: str


class FeedbackRequest(BaseModel):
    helpful: bool
    comment: str | None = None


def _user_id(request: web.Request) -> str:
    # App Service Easy Auth supplies the Entra object ID in this header. All
    # repository operations pair it with the requested conversation ID. The
    # DEMO_USER_ID fallback is intentionally shared when Easy Auth is disabled.
    return (
        request.headers.get("X-MS-CLIENT-PRINCIPAL-ID")
        or os.getenv("DEMO_USER_ID", "demo-user")
    )


def _json_response(model: BaseModel, status: int = 200) -> web.Response:
    return web.json_response(
        model.model_dump(mode="json", by_alias=True), status=status
    )


def _format_transcript(conversation: Any) -> str:
    # Rebuild model context from every persisted turn in the selected conversation.
    # Other conversation IDs are never included in this transcript.
    return "\n".join(
        f"{message.role.title()}: {message.content}"
        for message in conversation.messages
    )


def _assistant_text(turn: Any, assessment: Any | None) -> str:
    if assessment is not None:
        result = GovernanceWorkflowResult(intake=turn.intake, assessment=assessment)
        return "Assessment complete.\n\n" + result.model_dump_json(indent=2)
    return "\n".join(
        ["I need a few more details:"]
        + [f"{index}. {question}" for index, question in enumerate(turn.clarifying_questions, 1)]
    )


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(APP_ROOT / "templates" / "history_demo.html")


async def health(request: web.Request) -> web.Response:
    return web.json_response(
        {"status": "ok", "backend": request.app[BACKEND_KEY]}
    )


async def configuration(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "backend": request.app[BACKEND_KEY],
            "userId": _user_id(request),
        }
    )


async def create_conversation(request: web.Request) -> web.Response:
    payload = CreateConversationRequest.model_validate(await request.json())
    # The repository generates a new conversation UUID and binds it to this user.
    # The browser receives that UUID and uses it to open the new conversation.
    conversation = await request.app[REPOSITORY_KEY].create_conversation(
        _user_id(request), payload.title.strip() or "New governance intake"
    )
    return _json_response(conversation, status=201)


async def list_conversations(request: web.Request) -> web.Response:
    conversations = await request.app[REPOSITORY_KEY].list_conversations(
        _user_id(request)
    )
    return web.json_response(
        [
            conversation.model_dump(mode="json", by_alias=True)
            for conversation in conversations
        ]
    )


async def get_conversation(request: web.Request) -> web.Response:
    # aiohttp extracts conversation_id from the URL. The repository then checks
    # that this route-selected conversation belongs to the current user.
    conversation = await request.app[REPOSITORY_KEY].get_conversation(
        _user_id(request), request.match_info["conversation_id"]
    )
    return _json_response(conversation)


async def add_message(request: web.Request) -> web.Response:
    payload = AddMessageRequest.model_validate(await request.json())
    if not payload.content.strip():
        raise web.HTTPBadRequest(text="Message content is required.")

    repository = request.app[REPOSITORY_KEY]
    user_id = _user_id(request)
    # The URL identifies which UI conversation receives this message. Ownership is
    # still checked by the repository using user_id before any data is returned.
    conversation_id = request.match_info["conversation_id"]
    user_message = await repository.add_message(
        user_id,
        conversation_id,
        "user",
        payload.content.strip(),
    )
    # Reload all persisted turns, including the new user message, and send only
    # this conversation's reconstructed transcript to the Foundry intake agent.
    conversation = await repository.get_conversation(user_id, conversation_id)
    turn = await run_intake_conversation_turn(
        request.app[INTAKE_AGENT_KEY], _format_transcript(conversation)
    )
    assessment = None
    if turn.ready_for_assessment:
        assessment = await run_assessment(request.app[ASSESSMENT_AGENT_KEY], turn.intake)
    assistant_message = await repository.add_message(
        user_id,
        conversation_id,
        "assistant",
        _assistant_text(turn, assessment),
    )
    return web.json_response(
        {
            "userMessage": user_message.model_dump(mode="json", by_alias=True),
            "assistantMessage": assistant_message.model_dump(
                mode="json", by_alias=True
            ),
            "readyForAssessment": turn.ready_for_assessment,
        },
        status=201,
    )


async def set_feedback(request: web.Request) -> web.Response:
    payload = FeedbackRequest.model_validate(await request.json())
    # The route contains both parent conversation ID and target message ID, which
    # prevents feedback from being attached to an unrelated conversation turn.
    feedback = await request.app[REPOSITORY_KEY].set_feedback(
        _user_id(request),
        request.match_info["conversation_id"],
        request.match_info["message_id"],
        payload.helpful,
        payload.comment,
    )
    return _json_response(feedback)


async def delete_conversation(request: web.Request) -> web.Response:
    await request.app[REPOSITORY_KEY].delete_conversation(
        _user_id(request), request.match_info["conversation_id"]
    )
    return web.Response(status=204)


@web.middleware
async def error_middleware(
    request: web.Request, handler: Any
) -> web.StreamResponse:
    try:
        return await handler(request)
    except ConversationNotFoundError:
        return web.json_response({"error": "Conversation not found."}, status=404)
    except InvalidFeedbackTargetError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except (ValidationError, json.JSONDecodeError) as exc:
        return web.json_response({"error": f"Invalid request: {exc}"}, status=400)


def _create_repository(backend: str, credential: Any) -> ConversationRepository:
    # All backends implement the same ownership-aware contract, so route behavior
    # is unchanged when storage is switched through PERSISTENCE_BACKEND.
    if backend == "memory":
        return InMemoryConversationRepository()
    if backend == "cosmos":
        return create_cosmos_repository(credential)
    if backend == "cosmos-single":
        return create_cosmos_single_document_repository(credential)
    if backend in {"adls", "fabric"}:
        return create_data_lake_repository(credential)
    raise RuntimeError(f"Unsupported PERSISTENCE_BACKEND: {backend}")


async def app_context(app: web.Application):
    credential = create_runtime_credential()
    backend = os.getenv("PERSISTENCE_BACKEND", "memory").lower()
    fabric_credential = create_fabric_credential() if backend == "fabric" else None
    try:
        foundry_client = create_foundry_client(credential)
        app[CREDENTIAL_KEY] = credential
        app[BACKEND_KEY] = backend
        app[REPOSITORY_KEY] = _create_repository(
            backend, fabric_credential or credential
        )
        app[INTAKE_AGENT_KEY] = create_intake_agent(foundry_client)
        app[ASSESSMENT_AGENT_KEY] = create_assessment_agent(foundry_client)
        yield
    finally:
        if fabric_credential is not None:
            await fabric_credential.close()
        await credential.close()


def create_app(
    repository: ConversationRepository | None = None,
    intake_agent: Any | None = None,
    assessment_agent: Any | None = None,
    backend: str = "memory",
) -> web.Application:
    load_dotenv()
    app = web.Application(middlewares=[error_middleware])
    if repository is None or intake_agent is None or assessment_agent is None:
        app.cleanup_ctx.append(app_context)
    else:
        app[REPOSITORY_KEY] = repository
        app[INTAKE_AGENT_KEY] = intake_agent
        app[ASSESSMENT_AGENT_KEY] = assessment_agent
        app[BACKEND_KEY] = backend
    app.add_routes(
        [
            web.get("/", index),
            web.get("/health", health),
            web.get("/api/config", configuration),
            web.post("/api/conversations", create_conversation),
            web.get("/api/conversations", list_conversations),
            web.get("/api/conversations/{conversation_id}", get_conversation),
            web.post(
                "/api/conversations/{conversation_id}/messages", add_message
            ),
            web.put(
                "/api/conversations/{conversation_id}/messages/{message_id}/feedback",
                set_feedback,
            ),
            web.delete(
                "/api/conversations/{conversation_id}", delete_conversation
            ),
        ]
    )
    return app


def main() -> None:
    web.run_app(create_app(), port=int(os.getenv("PORT", "8000")))


if __name__ == "__main__":
    main()
