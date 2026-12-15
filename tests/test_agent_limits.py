"""Input and in-process limit guards for the three paid agent endpoints."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

import rate_limit


ROOT = Path(__file__).parents[1]


def _load(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


incident_handler = _load("limited_incident_handler", "agents/incident/index.py")
eval_handler = _load("limited_eval_handler", "agents/eval/index.py")
chat_handler = _load("limited_chat_handler", "agents/chat/index.py")


class _Request:
    def __init__(self, body, headers=None):
        self.body = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {}


class _Context:
    def __init__(self, body, cid="limit-test-conversation", headers=None):
        self.conversation_id = cid
        self.run_id = "run-limit-test"
        self.request = _Request(body, headers)
        self.store = None


def _drive(module, context):
    async def collect():
        return [json.loads(chunk) async for chunk in module.handler(context)]

    return asyncio.run(collect())


def test_sliding_window_expires_and_key_map_is_bounded(monkeypatch):
    rate_limit._WINDOWS.clear()
    clock = [100.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: clock[0])

    assert rate_limit.allow("test", "client", 2, 10.0)
    assert rate_limit.allow("test", "client", 2, 10.0)
    assert not rate_limit.allow("test", "client", 2, 10.0)
    clock[0] = 111.0
    assert rate_limit.allow("test", "client", 2, 10.0)

    for i in range(rate_limit._MAX_KEYS + 5):
        rate_limit.allow("bounded", str(i), 1, 60.0)
    assert len(rate_limit._WINDOWS) == rate_limit._MAX_KEYS


@pytest.mark.parametrize("module", [incident_handler, eval_handler, chat_handler])
def test_each_agent_rejects_oversized_raw_body_before_work(module, monkeypatch):
    called = []
    monkeypatch.setattr(module, "allow", lambda *args: called.append(args) or True)
    out = _drive(module, _Context("x" * (64 * 1024 + 1)))
    assert out[0]["status"] == "error"
    assert "64 KiB" in out[0]["error"]
    assert called == []


@pytest.mark.parametrize("module", [incident_handler, eval_handler, chat_handler])
def test_each_agent_rejects_rate_limited_client(module, monkeypatch):
    monkeypatch.setattr(module, "allow", lambda *args: False)
    out = _drive(module, _Context({}))
    assert out == [{"status": "error", "error": "rate limit exceeded; retry later"}]


def test_incident_rejects_unknown_id_and_bad_chaos_without_pipeline(monkeypatch):
    monkeypatch.setattr(incident_handler, "allow", lambda *args: True)
    monkeypatch.setattr(
        incident_handler, "run_until_approval",
        lambda *args, **kwargs: pytest.fail("pipeline must not run"),
    )

    unknown = _drive(incident_handler, _Context({"incident_id": "INC-unknown"}))
    assert unknown[0]["error"] == "incident_id is unknown"

    bad_chaos = _drive(incident_handler, _Context({
        "incident_id": "INC-001-checkout-db-pool",
        "chaos_config": {"disable_sources": "logs"},
    }))
    assert bad_chaos[0]["error"] == "chaos_config is invalid"


def test_eval_rejects_rows_pack_and_incident_before_scoring(monkeypatch):
    monkeypatch.setattr(eval_handler, "allow", lambda *args: True)
    monkeypatch.setattr(
        eval_handler, "score_incident", lambda *args: pytest.fail("must not score"),
    )
    monkeypatch.setattr(
        eval_handler, "summarize", lambda *args: pytest.fail("must not summarize"),
    )

    rows = _drive(eval_handler, _Context({"pack": "it-ops", "rows": [{}] * 51}))
    assert rows[0]["error"] == "rows is invalid"
    pack = _drive(eval_handler, _Context({"pack": "not-a-pack", "rows": []}))
    assert pack[0]["error"] == "pack is invalid"
    incident = _drive(eval_handler, _Context({"incident_id": "INC-unknown"}))
    assert incident[0]["error"] == "incident_id is unknown"
    scored_pack = _drive(eval_handler, _Context({
        "incident_id": "INC-001-checkout-db-pool", "pack": "not-a-pack",
    }))
    assert scored_pack[0]["error"] == "pack is invalid"


def test_eval_logs_exception_but_returns_generic_error(monkeypatch, capsys):
    monkeypatch.setattr(eval_handler, "allow", lambda *args: True)

    def explode(_incident):
        raise RuntimeError("sensitive gateway detail")

    monkeypatch.setattr(eval_handler, "score_incident", explode)
    out = _drive(eval_handler, _Context({"incident_id": "INC-001-checkout-db-pool"}))
    assert out == [{"status": "error", "error": "internal error"}]
    assert "RuntimeError: sensitive gateway detail" in capsys.readouterr().out


def test_chat_rejects_non_string_and_long_questions_before_store_read(monkeypatch):
    monkeypatch.setattr(chat_handler, "allow", lambda *args: True)
    assert _drive(chat_handler, _Context({"question": 42}))[0]["error"] == "question is invalid"
    assert _drive(chat_handler, _Context({"question": "q" * 2001}))[0]["error"] == "question is invalid"


def test_agent_client_key_uses_edgeone_ip_and_ignores_forwarded_for(monkeypatch):
    calls = []
    monkeypatch.setattr(chat_handler, "allow", lambda *args: calls.append(args) or False)
    _drive(chat_handler, _Context({}, headers={
        "EO-Client-IP": "203.0.113.8",
        "X-Forwarded-For": "198.51.100.1, 198.51.100.2",
    }))
    assert calls[0][1] == "203.0.113.8"

    calls.clear()
    _drive(chat_handler, _Context({}, headers={
        "X-Forwarded-For": "198.51.100.1, 198.51.100.2",
    }))
    # X-Forwarded-For is client-controlled; it must not pick the rate-limit bucket.
    assert calls[0][1] == "limit-test-conversation"
