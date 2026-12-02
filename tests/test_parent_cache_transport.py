"""The parent adapter is isolated from worker transport and fails closed."""

from __future__ import annotations

import copy
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from einherjar_cli.transport import parent_cache as cache

_real_command = cache.OpenCodeParent._command


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_ORG_ID", raising=False)
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENCODE", "1")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_parent")
    now = int(time.time() * 1000)
    session = {
        "id": "ses_parent",
        "model": dict(cache._MODEL),
        "location": {"directory": str(tmp_path)},
        "time": {"busy": now - 4000, "idle": now - 1000},
    }
    message = {
        "id": "msg_one",
        "type": "assistant",
        "model": dict(cache._MODEL),
        "time": {"created": now - 3000, "streamed": now - 2000, "completed": now - 1500},
        "finish": "stop",
    }
    model = {
        "id": "gpt-6.2-sol",
        "modelID": "gpt-6.2-sol",
        "providerID": "openai",
        "package": "@opencode/ai/providers/openai/responses",
        "enabled": True,
        "settings": {"compaction": {"type": "summary"}, "baseURL": "https://api.openai.com/v1"},
        "variants": [
            {
                "id": "medium",
                "settings": {
                    "reasoningEffort": "medium",
                    "reasoningSummary": "auto",
                    "include": ["reasoning.encrypted_content"],
                },
            }
        ],
    }
    data = {
        "/api/info": {"version": "2.4.2", "urls": ["http://127.0.0.1:28894"]},
        "/api/config": [
            {
                "type": "document",
                "info": {
                    "providers": {
                        "openai": {"models": {"gpt-6.2-sol": {"limit": {"context": 1050000}}}}
                    }
                },
            },
            {"type": "directory"},
        ],
        "/api/model": {"data": [model]},
        "/api/integration": {
            "data": [
                {
                    "id": "openai",
                    "connections": [{"type": "credential", "id": "cred_one", "method": "oauth"}],
                }
            ]
        },
        "/api/session/ses_parent": {"data": session},
        "/api/session/ses_parent/message?type=assistant&limit=1&order=desc": {"data": [message]},
        "/api/session/ses_parent/message?limit=2&order=desc": {"data": [{"type": "idle"}, message]},
        "/api/session/active": {"data": {}},
        "/api/session/ses_parent/generate": {
            "data": {
                "text": "",
                "tokens": {
                    "input": 4744,
                    "output": 0,
                    "reasoning": 0,
                    "cache": {"read": 22528, "write": 0},
                },
                "cost": 0,
            }
        },
    }
    calls = []

    def api(self, method, path, body=None, *, before_send=None):
        if self.stop.is_set() or (before_send is not None and not before_send()):
            return None
        calls.append((method, path, body))
        return copy.deepcopy(data.get(path))

    monkeypatch.setattr(cache.OpenCodeParent, "_api", api)
    monkeypatch.setattr(
        cache.OpenCodeParent, "_command", lambda self, args, timeout: "opencode v2.3.0\n"
    )
    return data, calls, threading.Event()


def parent(harness):
    _, _, stop = harness
    result = cache.discover_parent(stop)
    assert result is not None
    assert result.observe() is not None
    return result


def test_discovery_and_idle_observation(harness):
    data, calls, _ = harness
    adapter = parent(harness)
    activity = adapter.observe()
    message = data["/api/session/ses_parent/message?type=assistant&limit=1&order=desc"]["data"][0]
    assert activity == cache.ParentActivity(
        "msg_one", message["time"]["created"] / 1000, 1500, 1800, True
    )
    assert adapter.key == "http://127.0.0.1:28894|ses_parent"
    assert all("credential" not in path for _, path, _ in calls)


@pytest.mark.parametrize("ref", ["", "ses_../bad", "not-a-session", "ses_x?bad"])
def test_discovery_requires_exact_safe_parent_ref(harness, monkeypatch, ref):
    monkeypatch.setenv("OPENCODE_SESSION_ID", ref)
    assert cache.discover_parent(harness[2]) is None


def test_unreachable_service_is_retryable(harness):
    data, _, stop = harness
    info = data.pop("/api/info")
    with pytest.raises(cache.ParentUnavailable):
        cache.discover_parent(stop)
    data["/api/info"] = info
    assert parent(harness).observe().safe


@pytest.mark.parametrize(
    ("path", "mutate"),
    [
        ("/api/info", lambda x: x.update(version="2.4.3")),
        ("/api/info", lambda x: x.update(urls=["http://example.org:1234"])),
        ("/api/info", lambda x: x.update(urls=["http://127.0.0.1:1", "http://127.0.0.1:2"])),
        ("/api/config", lambda x: x[0]["info"].update(warming={"enabled": True})),
        (
            "/api/config",
            lambda x: x[0]["info"]["providers"]["openai"].update(
                settings={"promptCacheRetention": "24h"}
            ),
        ),
        ("/api/model", lambda x: x["data"][0]["settings"].update(baseURL="https://other.example")),
        ("/api/model", lambda x: x["data"][0].update(providerID="openrouter")),
        ("/api/integration", lambda x: x["data"][0]["connections"][0].update(method="key")),
        (
            "/api/integration",
            lambda x: x["data"][0]["connections"].append(
                {"type": "credential", "id": "cred_two", "method": "oauth"}
            ),
        ),
        ("/api/session/ses_parent", lambda x: x["data"]["model"].update(variant="high")),
        ("/api/session/ses_parent", lambda x: x["data"]["location"].update(directory="elsewhere")),
    ],
)
def test_unproven_configuration_fails_closed(harness, path, mutate):
    data, calls, stop = harness
    mutate(data[path])
    adapter = cache.discover_parent(stop)
    assert adapter is None or adapter.observe() is None
    assert not any(method == "post" for method, _, _ in calls)


def test_model_and_native_warmer_are_rechecked(harness):
    data, calls, _ = harness
    adapter = parent(harness)
    data["/api/config"][0]["info"]["warming"] = True
    assert adapter.observe() is None
    assert adapter.warm(lambda: True) is False
    assert not any(method == "post" for method, _, _ in calls)


def test_unrelated_configuration_and_an_explicitly_disabled_native_warmer(harness):
    data, _, _ = harness
    data["/api/config"][0]["info"].update(
        warming=False, update=False, commands={"warm-label": {"template": "not a cache setting"}}
    )
    assert parent(harness).observe().safe


def test_a_nested_claude_shell_cannot_select_its_outer_opencode_parent(harness, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cache.discover_parent(harness[2]) is None


def test_active_shell_does_not_prove_worker_ownership(harness):
    data, _, _ = harness
    data["/api/session/active"]["data"]["ses_parent"] = {"type": "running"}
    message = data["/api/session/ses_parent/message?type=assistant&limit=1&order=desc"]["data"][0]
    message["content"] = [{"type": "tool", "name": "shell", "state": {"status": "running"}}]
    adapter = parent(harness)
    assert adapter.observe().safe is False
    assert not adapter.warm(lambda: True)


@pytest.mark.parametrize(
    "change",
    [
        lambda msg, session: msg["time"].pop("completed"),
        lambda msg, session: msg["time"].pop("streamed"),
        lambda msg, session: msg.update(finish="tool-calls"),
        lambda msg, session: msg.update(error={"name": "error"}),
        lambda msg, session: msg.update(retry={"attempt": 1}),
        lambda msg, session: session["time"].update(busy=msg["time"]["created"] + 1),
        lambda msg, session: msg["model"].update(variant="high"),
        lambda msg, session: msg["time"].update(created=True),
    ],
)
def test_incomplete_or_superseded_idle_activity_is_not_safe(harness, change):
    data, _, _ = harness
    adapter = parent(harness)
    msg = data["/api/session/ses_parent/message?type=assistant&limit=1&order=desc"]["data"][0]
    session = data["/api/session/ses_parent"]["data"]
    change(msg, session)
    assert adapter.observe() is None


def test_warm_sends_exact_transient_request(harness):
    _, calls, _ = harness
    adapter = parent(harness)
    assert adapter.warm(lambda: True)
    posts = [(path, body) for method, path, body in calls if method == "post"]
    assert posts == [("/api/session/ses_parent/generate", {"prompt": cache.PROMPT})]


@pytest.mark.parametrize(
    "tokens",
    [
        None,
        {},
        {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": 1, "write": 2}},
        {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": 1}},
        {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": True, "write": 0}},
        {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": float("nan"), "write": 0}},
    ],
)
def test_missing_or_invalid_telemetry_is_not_a_success(harness, tokens):
    data, _, _ = harness
    adapter = parent(harness)
    data["/api/session/ses_parent/generate"]["data"]["tokens"] = tokens
    assert not adapter.warm(lambda: True)


def test_new_activity_between_observation_and_warm_is_not_sent(harness):
    data, calls, _ = harness
    adapter = parent(harness)
    data["/api/session/ses_parent/message?type=assistant&limit=1&order=desc"]["data"][0]["id"] = (
        "msg_new"
    )
    assert not adapter.warm(lambda: True)
    assert not any(method == "post" for method, _, _ in calls)


def test_later_compaction_or_selection_is_not_an_ordinary_idle_turn(harness):
    data, _, _ = harness
    adapter = parent(harness)
    latest = data["/api/session/ses_parent/message?limit=2&order=desc"]["data"]
    latest[1] = {"id": "msg_compaction", "type": "compaction"}
    assert adapter.observe() is None


def test_cancel_blocks_subprocess_and_warm(harness, monkeypatch):
    _, calls, stop = harness
    adapter = parent(harness)
    stop.set()
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("launched after stop"))
    assert _real_command(adapter, ["api", "get", "/api/info"], 1) is None
    assert not adapter.warm(lambda: True)
    assert not any(method == "post" for method, _, _ in calls)


def test_subprocess_is_bounded_and_decodes_json(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cache, "resolve_command", lambda args: args)

    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"data": {}}), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    adapter = cache.OpenCodeParent("ses_parent", "http://127.0.0.1:1", tmp_path, threading.Event())
    assert adapter._api("get", "/api/session/active") == {"data": {}}
    assert seen[0][1]["timeout"] == 15
    assert seen[0][1]["encoding"] == "utf-8"


def test_stop_during_resolution_prevents_launch(monkeypatch, tmp_path):
    stop = threading.Event()
    adapter = cache.OpenCodeParent("ses_parent", "http://127.0.0.1:1", tmp_path, stop)

    def resolve(argv):
        stop.set()
        return argv

    monkeypatch.setattr(cache, "resolve_command", resolve)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("launched after stop"))
    assert adapter._command(["api", "get", "/api/info"], 1) is None


def test_send_reservation_runs_after_resolution_and_can_refuse_launch(monkeypatch, tmp_path):
    adapter = cache.OpenCodeParent("ses_parent", "http://127.0.0.1:1", tmp_path, threading.Event())
    steps = []

    def resolve(argv):
        steps.append("resolve")
        return argv

    def refuse_send():
        steps.append("refuse send")
        return False

    monkeypatch.setattr(cache, "resolve_command", resolve)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("launched after refusal"))
    assert adapter._command(["api", "post", "/generate"], 1, before_send=refuse_send) is None
    assert steps == ["resolve", "refuse send"]


def test_subprocess_timeout_is_not_success(monkeypatch, tmp_path):
    adapter = cache.OpenCodeParent("ses_parent", "http://127.0.0.1:1", tmp_path, threading.Event())
    monkeypatch.setattr(cache, "resolve_command", lambda args: args)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("opencode", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    assert adapter._api("get", "/api/info") is None


def test_environment_override_fails_closed(harness, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    assert cache.discover_parent(harness[2]) is None
