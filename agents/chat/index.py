"""Incident-chat on the Makers agent runtime — Phase A6b (stretch).

POST /chat with {"incident_id": ..., "question": ...} on a conversation whose id is the
incident id. Session memory IS Makers `context.store` (RECON-B0 Q8): prior turns and the
incident's published events both live there, so a follow-up question keeps context across
invocations. Read-only — no new autonomy (ARCHITECTURE A6b).

The event log is read from the same `context.store` messages the incident runner
(agents/incident) published (system-role JSON events); chat turns are user/assistant
messages. That shared convention is the Track B `_storage.py` reconciliation point.
"""
from __future__ import annotations

import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from incident_chat import answer_about_incident  # noqa: E402
from llm_client import begin_model_run  # noqa: E402
from rate_limit import allow  # noqa: E402

_MAX_BODY_BYTES = 64 * 1024
_CLIENT_LIMIT = 20
_GLOBAL_LIMIT = 120


def _message_content(message) -> str:
    if isinstance(message, dict):
        return message.get("content", ""), message.get("role", "")
    return getattr(message, "content", ""), getattr(message, "role", "")


async def _read_store(store, conversation_id: str):
    """Split the conversation's stored messages into (events, chat_history)."""
    events, history = [], []
    if store is None:
        return events, history
    for message in await store.get_messages(conversation_id, order="asc") or []:
        content, role = _message_content(message)
        if role == "system":
            try:
                events.append(json.loads(content))
            except (TypeError, ValueError):
                continue
        elif role in ("user", "assistant"):
            history.append({"role": role, "content": content})
    return events, history


def _client_key(request, conversation_id: str) -> str:
    headers = getattr(request, "headers", None)
    if headers is not None:
        client_ip = headers.get("EO-Client-IP")
        if client_ip:
            return str(client_ip).strip()
        forwarded = headers.get("X-Forwarded-For")
        if forwarded:
            return str(forwarded).split(",", 1)[0].strip()
    return conversation_id


async def handler(context):
    conversation_id = getattr(context, "conversation_id", None) or "incident-unknown"
    store = getattr(context, "store", None)
    request = getattr(context, "request", None)
    raw_body = getattr(request, "body", None) or "{}"
    raw_size = len(raw_body) if isinstance(raw_body, bytes) else len(str(raw_body).encode("utf-8"))
    if raw_size > _MAX_BODY_BYTES:
        yield json.dumps({"status": "error", "error": "request body exceeds 64 KiB"})
        return
    if (
        not allow("chat-client", _client_key(request, conversation_id), _CLIENT_LIMIT, 60.0)
        or not allow("chat-global", "global", _GLOBAL_LIMIT, 3600.0)
    ):
        yield json.dumps({"status": "error", "error": "rate limit exceeded; retry later"})
        return

    try:
        body = json.loads(raw_body)
    except (TypeError, ValueError):
        yield json.dumps({"status": "error", "error": "request body is not valid JSON"})
        return
    if not isinstance(body, dict):
        yield json.dumps({"status": "error", "error": "request body must be a JSON object"})
        return

    incident_id = body.get("incident_id") or conversation_id
    question = body.get("question")
    if not isinstance(question, str) or len(question) > 2000:
        yield json.dumps({"status": "error", "error": "question is invalid"})
        return
    question = question.strip()
    if not question:
        yield json.dumps({"status": "error", "error": "question is required"})
        return

    events, history = await _read_store(store, conversation_id)
    if not events:
        yield json.dumps(
            {"status": "error", "error": f"no event log found for incident {incident_id}"}
        )
        return

    begin_model_run(incident_id)
    result = answer_about_incident(incident_id, question, events, history)

    if store is not None:
        await store.append_message(conversation_id, "user", question)
        await store.append_message(conversation_id, "assistant", result["answer"])

    yield json.dumps({"status": "ok", "incident_id": incident_id, **result})
