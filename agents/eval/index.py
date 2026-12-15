"""Eval runner on the Makers agent runtime — Phase B2 (Track B logic, agent-hosted).

Real scoring needs the full pipeline (crewai + live gateway), which only exists on
the agent server image (RECON-B0 addendum 5) — the lean /api cloud-function bundle
cannot import it and is capped at 120 s. So the runner lives here and the frontend
orchestrates: one invocation per incident (stays inside the per-run limit), then a
finalize invocation aggregates, and POST /api/eval caches the summary in the store.

Requests (route: POST /eval):
  {"incident_id": "..."}          -> score that one labeled incident, return the row
  {"pack": "...", "rows": [...]}  -> aggregate rows into the cacheable summary
"""
from __future__ import annotations

import json
import os
import sys

# The deployed bundle routes agents/<name>/index.py; the shared modules live at the
# project root, so make sure it is importable (mirrors agents/incident/index.py).
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import incidents  # noqa: E402
from evaluation import score_incident, summarize  # noqa: E402
from rate_limit import allow  # noqa: E402

_MAX_BODY_BYTES = 64 * 1024
_CLIENT_LIMIT = 30
_GLOBAL_LIMIT = 200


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
    conversation_id = getattr(context, "conversation_id", None) or "eval-unknown"
    request = getattr(context, "request", None)
    raw_body = getattr(request, "body", None) or "{}"
    raw_size = len(raw_body) if isinstance(raw_body, bytes) else len(str(raw_body).encode("utf-8"))
    if raw_size > _MAX_BODY_BYTES:
        yield json.dumps({"status": "error", "error": "request body exceeds 64 KiB"})
        return
    if (
        not allow("eval-client", _client_key(request, conversation_id), _CLIENT_LIMIT, 60.0)
        or not allow("eval-global", "global", _GLOBAL_LIMIT, 3600.0)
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
    if "pack" in body and body["pack"] not in incidents.PACKS:
        yield json.dumps({"status": "error", "error": "pack is invalid"})
        return

    try:
        if body.get("rows") is not None:
            pack = body.get("pack") or incidents.DEFAULT_PACK
            rows = body["rows"]
            if (
                not isinstance(rows, list)
                or len(rows) > 50
                or any(not isinstance(row, dict) for row in rows)
            ):
                yield json.dumps({"status": "error", "error": "rows is invalid"})
                return
            yield json.dumps({"status": "ok", "summary": summarize(pack, body["rows"])})
            return

        incident_id = body.get("incident_id")
        if not isinstance(incident_id, str) or not incident_id or len(incident_id) > 64:
            yield json.dumps({"status": "error", "error": "incident_id (or rows) is required"})
            return
        try:
            incident, _ = incidents.find_incident(incident_id)
        except KeyError:
            yield json.dumps({"status": "error", "error": "incident_id is unknown"})
            return
        row = score_incident(incident)
        yield json.dumps({"status": "ok", "row": row})
    except Exception as e:  # scoring failures must surface, never hang the board
        print(f"eval handler error: {type(e).__name__}: {e}")
        yield json.dumps({"status": "error", "error": "internal error"})
