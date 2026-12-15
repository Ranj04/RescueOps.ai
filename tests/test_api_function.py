"""HTTP-level validation and failure semantics for cloud-functions/api."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).parents[1]
CF = ROOT / "cloud-functions"
API = CF / "api"
sys.path.insert(0, str(CF))
sys.path.insert(0, str(API))

spec = importlib.util.spec_from_file_location("api_function_under_test", API / "index.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class _Store:
    def __init__(self):
        self.kv = {}
        self.messages = {}

    def get(self, key):
        return self.kv.get(key)

    def put(self, key, value):
        self.kv[key] = value

    def delete_key(self, key):
        self.kv.pop(key, None)

    def append_message(self, cid, role, content):
        self.messages.setdefault(cid, []).append({"role": role, "content": content})

    def get_messages(self, cid, limit=100, order="asc"):
        messages = list(self.messages.get(cid, []))
        if order == "desc":
            messages.reverse()
        return messages[:limit]


class _TrackingIO(io.BytesIO):
    def __init__(self, data=b""):
        super().__init__(data)
        self.read_called = False

    def read(self, *args, **kwargs):
        self.read_called = True
        return super().read(*args, **kwargs)


class _Handler(api.handler):
    def __init__(self, method, path, store, body=None, headers=None):
        raw = b"" if body is None else (
            body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        )
        self.command = method
        self.path = path
        self.headers = dict(headers or {})
        self.headers.setdefault("Content-Length", str(len(raw)))
        self.rfile = _TrackingIO(raw)
        self.wfile = io.BytesIO()
        self.context = SimpleNamespace(agent=SimpleNamespace(store=store))
        self.client_address = ("192.0.2.10", 12345)
        self.status = None
        self.response_headers = {}

    def send_response(self, status, message=None):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass


def _request(method, path, store=None, body=None, headers=None):
    instance = _Handler(method, path, store or _Store(), body, headers)
    if method == "GET":
        instance.do_GET()
    else:
        instance.do_POST()
    raw = instance.wfile.getvalue().decode("utf-8")
    content_type = instance.response_headers.get("Content-Type", "")
    payload = json.loads(raw) if "json" in content_type else raw
    return instance, payload


@pytest.fixture(autouse=True)
def _allow_requests(monkeypatch):
    monkeypatch.setattr(api, "allow", lambda *args: True)


def test_body_over_64k_returns_413_without_reading():
    instance, payload = _request(
        "POST", "/api/incidents", headers={"Content-Length": str(64 * 1024 + 1)},
    )
    assert instance.status == 413
    assert payload == {"error": "request body exceeds 64 KiB"}
    assert instance.rfile.read_called is False


@pytest.mark.parametrize("value", ["not-an-int", "-1"])
def test_bad_content_length_returns_400(value):
    instance, payload = _request(
        "POST", "/api/approval", headers={"Content-Length": value},
    )
    assert instance.status == 400
    assert payload == {"error": "invalid Content-Length"}


def test_rate_limit_returns_json_429(monkeypatch):
    monkeypatch.setattr(api, "allow", lambda *args: False)
    instance, payload = _request("POST", "/api/approval", body={})
    assert instance.status == 429
    assert payload == {"error": "rate limit exceeded"}


def test_sms_rate_limit_returns_twiml(monkeypatch):
    monkeypatch.setattr(api, "allow", lambda *args: False)
    instance, payload = _request("POST", "/api/sms/inbound", body=b"")
    assert instance.status == 429
    assert "<Response>" in payload and "rate limit exceeded" in payload


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/events?incident=INC-1&since=-1", None),
        ("GET", "/api/incidents?pack=../../bad", None),
        ("GET", "/api/eval?pack=UPPER", None),
        ("POST", "/api/incidents", {"pack": "it-ops", "incidents": [{"id": 42}]}),
        ("POST", "/api/incidents", {"pack": "it-ops", "incidents": [{"id": "INC-1", "alert": {}}]}),
        ("POST", "/api/incidents", {"pack": "it-ops", "incidents": [{"id": "INC-1", "title": "t" * 501}]}),
        ("POST", "/api/incidents", {"pack": "bad_pack", "incidents": []}),
        ("POST", "/api/chaos", {"disable_sources": "logs"}),
        ("POST", "/api/chaos", {"break_primary_model": 1}),
        ("POST", "/api/approval", {"incident_id": "INC-1", "approved": "yes"}),
        ("POST", "/api/approval", {"incident_id": "INC-1", "approved": True,
                                      "note": "x" * 501}),
        ("POST", "/api/eval", {"pack": "bad_pack", "summary": {"aggregate": {}}}),
    ],
)
def test_invalid_inputs_return_400(method, path, body):
    instance, payload = _request(method, path, body=body)
    assert instance.status == 400
    assert "error" in payload


def test_exception_is_logged_but_500_is_generic(capsys):
    class _BrokenStore(_Store):
        def get(self, key):
            raise RuntimeError("private storage detail")

    instance, payload = _request("GET", "/api/packs", store=_BrokenStore())
    assert instance.status == 500
    assert payload == {"error": "internal error"}
    assert "RuntimeError: private storage detail" in capsys.readouterr().out


def test_event_store_read_failure_is_logged(capsys):
    class _BrokenStore(_Store):
        def get_messages(self, cid, limit=100, order="asc"):
            raise RuntimeError("event backend unavailable")

    assert api.Storage(_BrokenStore()).read_events("INC-1") == []
    assert "RuntimeError: event backend unavailable" in capsys.readouterr().out


def test_kill_real_feed_only_chaos_summary_names_real_feed():
    store = _Store()
    instance, payload = _request("POST", "/api/chaos", store=store, body={
        "incident_id": "INC-1", "kill_real_feed": True,
    })
    assert instance.status == 200
    events = api.Storage(store).read_events("INC-1")
    summary = events[-1]["payload"]["summary"]
    assert "real feed" in summary
    assert "primary model" not in summary


def test_valid_approval_still_appends_recorded_decision():
    store = _Store()
    storage = api.Storage(store)
    storage.append_event(
        "INC-1", "system", "approval_requested",
        {"summary": "Approval needed.", "action": "rollback"},
    )
    instance, payload = _request("POST", "/api/approval", store=store, body={
        "incident_id": "INC-1",
        "approved": True,
        "approver": "human-ui",
        "note": "ship it",
    })
    assert instance.status == 200
    assert payload["type"] == "approval_granted"
    assert payload["payload"]["approver"] == "human-ui"
    decisions = [event for event in storage.read_events("INC-1")
                 if event["type"] == "approval_granted"]
    assert len(decisions) == 1
