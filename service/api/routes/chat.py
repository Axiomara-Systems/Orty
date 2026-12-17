import asyncio
import logging
import re
import time

from fastapi import APIRouter, Depends, Request

from service.api.deps import get_request_auth, get_runtime
from service.ai import ChatRequestContext
from service.config import settings
from service.embeddings.retriever import format_recall
from service.models.schemas import ChatRequest, ChatResponse, EscalationContext

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post('/chat', response_model=ChatResponse)
async def chat(payload: ChatRequest, request: Request, auth: dict = Depends(get_request_auth)):
    request_start = time.perf_counter()
    runtime = get_runtime(request)
    incoming_conversation_id = None if payload.reset_conversation else payload.conversation_id
    conversation_id = runtime.memory_store.ensure_conversation_id(incoming_conversation_id)
    client_id = auth.get("client_id")

    history = runtime.memory_store.get_recent_messages(
        conversation_id,
        limit=payload.history_limit,
        client_id=client_id,
    )
    recall_messages: list[dict[str, str]] = []
    if settings.ORTY_SEMANTIC_RECALL_ENABLED and payload.escalation_context is not None and client_id:
        recall_messages = await _semantic_recall_messages(runtime, client_id, payload.message, conversation_id)
    effective_history = [
        *recall_messages,
        *history,
        *[{"role": msg.role, "content": msg.content} for msg in payload.recent_messages],
        *_escalation_context_messages(payload.escalation_context),
    ]
    generated = await runtime.ai_service.generate_with_meta(
        payload.message,
        history=effective_history,
        request_context=ChatRequestContext(
            channel="api",
            conversation_id=conversation_id,
            auth_method=auth.get("auth_method"),
            current_client={**(auth.get("client") or {}), "is_admin": bool(auth.get("is_admin"))} if auth.get("client") else None,
            requested_client_name=payload.client,
            assistant_name=payload.assistant_name,
            personality_preset=payload.personality_preset,
            client_system_prompt=payload.system_prompt,
            tools=payload.tools,
            tool_choice=payload.tool_choice,
        ),
    )
    reply = generated["reply"]
    tool_calls = generated.get("tool_calls") or []
    tool_request_id = generated.get("tool_request_id")
    tool_call_metadata = generated.get("tool_call_metadata") or []

    if payload.persist:
        # With a turn_id from the device, the same turn arriving later through transcript sync is not stored twice.
        runtime.memory_store.append_message(
            conversation_id, 'user', payload.transcript_message or payload.message, client_id=client_id,
            turn_id=payload.turn_id, occurred_at=payload.occurred_at,
        )
        # Only a search Orty ran himself is recorded. Findings the phone fetched and wrapped around the question
        # stay out of the transcript: it keeps the question and the answer.
        searched = _own_web_search(payload.message, generated)
        if searched:
            runtime.memory_store.append_message(
                conversation_id, 'tool', f"web_search: {searched}", client_id=client_id,
                turn_id=payload.turn_id,
                occurred_at=(payload.occurred_at + 1) if payload.occurred_at is not None else None,
            )
        if reply.strip():
            runtime.memory_store.append_message(
                conversation_id, 'assistant', reply, client_id=client_id,
                turn_id=payload.turn_id,
                occurred_at=(payload.occurred_at + 2) if payload.occurred_at is not None else None,
            )

    logger.info(
        "chat_request_completed conversation_id=%s client_id=%s provider=%s handled_by=%s fallback_used=%s total_ms=%d message_chars=%d history=%d",
        conversation_id,
        client_id or "(root)",
        generated.get("provider"),
        generated.get("handled_by"),
        bool(generated.get("fallback_used", False)),
        int((time.perf_counter() - request_start) * 1000),
        len(payload.message),
        len(history),
    )

    return ChatResponse(
        reply=reply,
        conversation_id=conversation_id,
        used_history=len(history),
        tool_calls=tool_calls,
        tool_request_id=tool_request_id,
        tool_call_metadata=tool_call_metadata,
        handled_by=generated.get("handled_by"),
        provider=generated.get("provider"),
        fallback_used=bool(generated.get("fallback_used", False)),
        context_version=payload.escalation_context.context_version if payload.escalation_context else None,
        summary_id=payload.escalation_context.summary_id if payload.escalation_context else None,
    )


_WEB_SEARCH_CALL = re.compile(r"^\s*/tool\s+web_search\s+(.+)$", re.IGNORECASE | re.DOTALL)


def _own_web_search(message: str, generated: dict) -> str | None:
    """The query, when Orty ran the web_search tool for this turn; None for anything else."""
    if generated.get("handled_by") != "tool":
        return None
    match = _WEB_SEARCH_CALL.match(message)
    return match.group(1).strip()[:300] if match else None


async def _semantic_recall_messages(runtime, client_id: str, message: str, conversation_id: str) -> list[dict[str, str]]:
    """Fuller recall for escalated turns: relevant older turns and memories, never blocking the reply."""
    try:
        result = await asyncio.to_thread(
            runtime.retriever.retrieve, client_id, message,
            conversation_id=conversation_id, exclude_recent_in_conversation=20,
        )
    except Exception:
        logger.exception("semantic recall failed; continuing without it")
        return []
    text = format_recall(result)
    logger.info("semantic_recall mode=%s items=%d", result.mode, len(result.items))
    return [{"role": "system", "content": text}] if text else []


def _escalation_context_messages(context: EscalationContext | None) -> list[dict[str, str]]:
    if context is None:
        return []

    messages: list[dict[str, str]] = []
    if context.local_summary:
        messages.append(
            {
                "role": "system",
                "content": (
                    "Escalation context from Alfred (local summary):\n"
                    f"{context.local_summary}"
                ),
            }
        )
    for msg in context.recent_messages:
        messages.append({"role": msg.role, "content": msg.content})
    return messages
