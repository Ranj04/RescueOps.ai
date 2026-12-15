"""RescueOps /api cloud function (Track B) — every route under one function.

Makers maps cloud-functions/api/index.py to /api with a catch-all
(^/api(?:/.*)?$ per observed route generation), so this one handler serves
the whole ARCHITECTURE §4 surface:

  GET  /api/health
  GET  /api/packs                      -> pack names for the domain switcher
  GET  /api/incidents?pack=it-ops      -> incident summaries for the picker
  POST /api/incidents                  -> upsert {pack, incidents:[...]} (seed)
  GET  /api/events?incident=X&since=N  -> §4 events, seq > N
  POST /api/approval                   -> {incident_id, approved, approver?, note?}
  GET  /api/chaos                      -> current chaos flags
  POST /api/chaos                      -> set flags (+ chaos event if incident_id)
  GET  /api/eval?pack=it-ops           -> cached eval summary or null
  POST /api/eval                       -> cache {pack, summary} (scored by the
                                          /eval agent; this endpoint only persists)
  POST /api/sms/inbound                -> Twilio webhook (§6A): signature +
                                          allowlist, YES/NO grammar, SAME
                                          approval writer as the web panel
"""

import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

# EdgeOne loads index.py as a top-level module without package context; only
# the bundle root is importable by default, so both dirs go on sys.path.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PARENT_DIR = os.path.dirname(_THIS_DIR)
for _d in (_THIS_DIR, _PARENT_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from _storage import Storage  # noqa: E402
from _ratelimit import allow  # noqa: E402
from _sms import parse_reply, twiml, validate_twilio_signature  # noqa: E402

CHAOS_DEFAULTS = {"disable_sources": [], "break_primary_model": False, "kill_real_feed": False}
MAX_BODY_BYTES = 64 * 1024
PACK_RE = re.compile(r"^[a-z0-9-]{1,32}$")
POST_LIMITS = {
    "/approval": (20, 200),
    "/incidents": (10, 100),
    "/chaos": (30, 300),
    "/eval": (10, 100),
    "/sms/inbound": (30, 300),
}


def find_pending_approval(storage, incident_id):
    """The latest approval_requested not yet answered, or None."""
    pending = None
    for event in storage.read_events(incident_id):
        if event["type"] == "approval_requested":
            pending = event
        elif event["type"] in ("approval_granted", "approval_denied"):
            pending = None
    return pending


def decide_approval(storage, incident_id, approved, channel, approver, note=""):
    """THE approval writer — both channels (web panel, SMS) come through here,
    so first response wins and the §4 stream gets exactly one approval event.
    Returns the appended event, or None when nothing is pending (race lost)."""
    pending = find_pending_approval(storage, incident_id)
    if pending is None:
        return None
    verb = "approved" if approved else "denied"
    return storage.append_event(
        incident_id, "human",
        "approval_granted" if approved else "approval_denied",
        {"summary": f"Human {verb} the risky action from the {channel} {'panel' if channel == 'web' else 'channel'}.",
         "channel": channel,
         "approver": approver,
         "note": note,
         "action": pending["payload"].get("action")},
    )


def pending_approvals(storage):
    """Incident ids with an unanswered approval, across every pack."""
    ids = []
    for pack in storage.get_json("packs", ["it-ops"]):
        for inc in storage.get_json(f"incidents:{pack}", []):
            if find_pending_approval(storage, inc["id"]) is not None:
                ids.append(inc["id"])
    return ids


class handler(BaseHTTPRequestHandler):
    # -- plumbing ----------------------------------------------------------
    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self, length):
        if length <= 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("request body is not valid JSON")
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        return body

    def _client_ip(self):
        client_ip = self.headers.get("EO-Client-IP")
        if client_ip:
            return client_ip.strip()
        return self.client_address[0]

    def _post_rejection(self, path, status, message):
        if path == "/sms/inbound":
            return self._xml(status, twiml(message))
        return self._json(status, {"error": message})

    def _route(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api"):
            path = path[len("/api"):] or "/"
        return path.rstrip("/") or "/", {
            k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()
        }

    def do_GET(self):
        path, q = self._route()
        try:
            storage = Storage(self.context.agent.store)
            if path == "/health":
                return self._json(200, {"status": "ok", "ts": time.time()})
            if path == "/packs":
                return self._json(200, storage.get_json("packs", ["it-ops"]))
            if path == "/incidents":
                pack = q.get("pack", "it-ops")
                if not PACK_RE.fullmatch(pack):
                    return self._json(400, {"error": "pack is invalid"})
                return self._json(200, storage.get_json(f"incidents:{pack}", []))
            if path == "/events":
                incident = q.get("incident")
                if not incident:
                    return self._json(400, {"error": "incident is required"})
                try:
                    since = int(q.get("since", 0))
                except (TypeError, ValueError):
                    return self._json(400, {"error": "since must be a non-negative integer"})
                if since < 0:
                    return self._json(400, {"error": "since must be a non-negative integer"})
                return self._json(200, storage.read_events(incident, since))
            if path == "/chaos":
                return self._json(200, storage.get_json("chaos", CHAOS_DEFAULTS))
            if path == "/eval":
                pack = q.get("pack", "it-ops")
                if not PACK_RE.fullmatch(pack):
                    return self._json(400, {"error": "pack is invalid"})
                return self._json(200, storage.get_json(f"eval:{pack}"))
            return self._json(404, {"error": f"no such route: GET {path}"})
        except Exception as e:
            print(f"api GET error: {type(e).__name__}: {e}")
            return self._json(500, {"error": "internal error"})

    def do_POST(self):
        path, q = self._route()
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length not in (None, "") else 0
        except (TypeError, ValueError):
            return self._post_rejection(path, 400, "invalid Content-Length")
        if length < 0:
            return self._post_rejection(path, 400, "invalid Content-Length")
        if length > MAX_BODY_BYTES:
            return self._post_rejection(path, 413, "request body exceeds 64 KiB")

        limits = POST_LIMITS.get(path)
        if limits is not None:
            client_limit, global_limit = limits
            if (
                not allow(f"api:{path}:client", self._client_ip(), client_limit, 60.0)
                or not allow(f"api:{path}:global", "global", global_limit, 60.0)
            ):
                return self._post_rejection(path, 429, "rate limit exceeded")

        try:
            storage = Storage(self.context.agent.store)
            if path == "/sms/inbound":
                # Twilio posts form-encoded, not JSON.
                return self._sms_inbound(storage, length)
            try:
                body = self._body(length)
            except ValueError as e:
                return self._json(400, {"error": str(e)})

            if path == "/incidents":
                pack = body.get("pack", "it-ops")
                incidents = body.get("incidents", [])
                if not isinstance(pack, str) or not PACK_RE.fullmatch(pack):
                    return self._json(400, {"error": "pack is invalid"})
                if (
                    not isinstance(incidents, list)
                    or len(incidents) > 100
                    or any(
                        not isinstance(incident, dict)
                        or not isinstance(incident.get("id"), str)
                        or not incident["id"]
                        or len(incident["id"]) > 64
                        # The picker renders these as text; non-strings crash it.
                        or any(
                            not isinstance(incident.get(field, ""), str)
                            or len(incident.get(field, "")) > 500
                            for field in ("title", "alert")
                        )
                        for incident in incidents
                    )
                ):
                    return self._json(400, {"error": "incidents is invalid"})
                storage.put_json(f"incidents:{pack}", incidents)
                packs = storage.get_json("packs", [])
                if pack not in packs:
                    storage.put_json("packs", packs + [pack])
                return self._json(200, {"pack": pack, "count": len(incidents)})

            if path == "/approval":
                return self._approval(storage, body)

            if path == "/chaos":
                sources = body.get("disable_sources", [])
                if (
                    "disable_sources" in body
                    and (
                        not isinstance(sources, list)
                        or len(sources) > 10
                        or any(not isinstance(source, str) or len(source) > 64 for source in sources)
                    )
                ):
                    return self._json(400, {"error": "disable_sources is invalid"})
                for key in ("break_primary_model", "kill_real_feed"):
                    if key in body and not isinstance(body[key], bool):
                        return self._json(400, {"error": f"{key} must be a boolean"})
                incident = body.get("incident_id")
                if incident is not None and (
                    not isinstance(incident, str) or not incident or len(incident) > 64
                ):
                    return self._json(400, {"error": "incident_id is invalid"})
                flags = storage.get_json("chaos", dict(CHAOS_DEFAULTS))
                for key in CHAOS_DEFAULTS:
                    if key in body:
                        flags[key] = body[key]
                storage.put_json("chaos", flags)
                if incident:
                    active = bool(flags["disable_sources"]) or flags["break_primary_model"] or flags["kill_real_feed"]
                    event_type = "chaos_injected" if active else "chaos_cleared"
                    named_flags = list(flags["disable_sources"])
                    if flags["break_primary_model"]:
                        named_flags.append("primary model")
                    if flags["kill_real_feed"]:
                        named_flags.append("real feed")
                    named = ", ".join(named_flags)
                    summary = (f"Chaos injected: {named} degraded by the operator."
                               if active else "All chaos flags cleared — systems restored.")
                    storage.append_event(incident, "chaos", event_type,
                                         {"summary": summary, "flags": flags})
                return self._json(200, flags)

            if path == "/eval":
                # Scoring runs on the /eval agent (needs the full pipeline);
                # this endpoint only persists the summary it produced.
                pack = body.get("pack")
                summary = body.get("summary")
                if (
                    not isinstance(pack, str)
                    or not PACK_RE.fullmatch(pack)
                    or not isinstance(summary, dict)
                    or "aggregate" not in summary
                ):
                    return self._json(400, {"error": "pack and summary{aggregate,...} are required"})
                storage.put_json(f"eval:{pack}", summary)
                return self._json(200, summary)

            return self._json(404, {"error": f"no such route: POST {path}"})
        except Exception as e:
            print(f"api POST error: {type(e).__name__}: {e}")
            if path == "/sms/inbound":
                return self._xml(500, twiml("Internal error."))
            return self._json(500, {"error": "internal error"})

    # -- approval (one state machine, channel=web here) ---------------------
    def _approval(self, storage, body):
        incident = body.get("incident_id")
        approved = body.get("approved")
        approver = body.get("approver", "human-ui")
        note = body.get("note", "")
        if not isinstance(incident, str) or not incident or len(incident) > 64:
            return self._json(400, {"error": "incident_id is invalid"})
        if not isinstance(approved, bool):
            return self._json(400, {"error": "approved must be a boolean"})
        if not isinstance(approver, str) or len(approver) > 64:
            return self._json(400, {"error": "approver is invalid"})
        if not isinstance(note, str) or len(note) > 500:
            return self._json(400, {"error": "note is invalid"})
        event = decide_approval(
            storage, incident, approved,
            channel="web", approver=approver, note=note,
        )
        if event is None:
            return self._json(409, {"error": "no approval pending", "resolved": True})
        return self._json(200, event)

    # -- §6A inbound SMS (Twilio webhook) ------------------------------------
    def _xml(self, status, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/xml; charset=UTF-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _sms_inbound(self, storage, length):
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
        params = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

        auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
        webhook_url = os.getenv("SMS_WEBHOOK_URL", "")
        if not auth_token:
            return self._xml(503, twiml("SMS channel is not configured."))
        if not validate_twilio_signature(
            webhook_url, params, self.headers.get("X-Twilio-Signature", ""), auth_token
        ):
            print(f"sms/inbound REJECTED: bad signature from {params.get('From')!r}")
            return self._xml(403, twiml("Rejected."))
        sender = params.get("From", "")
        if sender != os.getenv("ONCALL_PHONE_NUMBER", ""):
            # Security floor: only the registered on-call number is an approver.
            print(f"sms/inbound REJECTED: unregistered sender {sender!r}")
            return self._xml(403, twiml("This number is not the registered on-call engineer."))

        approved, incident_id, reply = parse_reply(params.get("Body", ""), pending_approvals(storage))
        if incident_id is None:
            return self._xml(200, twiml(reply))

        storage.append_event(
            incident_id, "human", "oncall_reply",
            {"summary": f"On-call engineer replied {'YES' if approved else 'NO'} by SMS.",
             "channel": "sms", "body": params.get("Body", "")},
        )
        # Same writer as the web panel — first response wins.
        event = decide_approval(
            storage, incident_id, approved, channel="sms", approver=sender,
        )
        if event is None:
            return self._xml(200, twiml(f"{incident_id} was already resolved by another channel."))
        verb = "approved" if approved else "denied"
        return self._xml(200, twiml(f"Got it — {incident_id} {verb}. The run will resume."))

