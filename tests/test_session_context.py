"""Worker context is the latest measured request, not the session's token total."""

import os
import subprocess

import pytest

from einherjar_cli.transport import session_context
from einherjar_cli.transport.session_context import ContextUsage, read_context_usage

REF = "ses_worker-1"
ROUTE = {"providerID": "openai", "id": "worker-model", "variant": "high"}


def completed_request():
    return {
        "type": "assistant",
        "time": {"completed": 42},
        "model": ROUTE,
        "tokens": {
            "input": 140_000,
            "cache": {"read": 530_000, "write": 10_000},
            "output": 5_000,
            "reasoning": 1_000,
        },
    }


@pytest.fixture
def api(monkeypatch, tmp_path):
    workspace = str(tmp_path / "worker project")
    replies = {
        "session.message.list": {"data": [completed_request()]},
        "session.get": {
            "data": {
                "id": REF,
                "location": {"directory": workspace},
                "tokens": {"input": 4_000_000},
            }
        },
        "model.list": {
            "location": {"directory": workspace},
            "data": [
                {"providerID": "other-provider", "id": "worker-model", "limit": {"input": 128_000}},
                {
                    "providerID": "openai",
                    "id": "worker-model",
                    "limit": {"input": 1_000_000, "context": 1_050_000},
                },
            ],
        },
    }
    calls = []

    def get(operation, *params):
        calls.append((operation, *params))
        return replies[operation]

    monkeypatch.setattr(session_context, "_opencode_get", get)
    return replies, calls, workspace


def test_latest_request_counts_cached_input_and_uses_the_workers_location(api):
    replies, calls, workspace = api
    replies["session.message.list"]["data"].insert(
        0, {"type": "assistant", "time": {"streamed": 43}, "model": ROUTE}
    )
    assert read_context_usage(REF) == ContextUsage(680_000, 1_000_000)
    assert calls == [
        ("session.message.list", f"sessionID={REF}", "type=assistant", "limit=4", "order=desc"),
        ("session.get", f"sessionID={REF}"),
        ("model.list", f"location[directory]={workspace}"),
    ]


@pytest.mark.parametrize(
    "limit,expected",
    [
        ({"context": 900_000}, 900_000),
        ({"input": 1_000_000, "context": 900_000}, 900_000),
        ({"input": 1_000_000}, 1_000_000),
        ({"input": 0, "context": 900_000}, None),
    ],
)
def test_effective_input_window(api, limit, expected):
    replies, _, _ = api
    replies["model.list"]["data"][1]["limit"] = limit
    assert read_context_usage(REF) == (ContextUsage(680_000, expected) if expected else None)


def test_no_completed_usage_leaves_context_unknown(api):
    replies, calls, _ = api
    replies["session.message.list"]["data"] = [{"type": "assistant", "time": {"created": 43}}]
    assert read_context_usage(REF) is None
    assert len(calls) == 1


@pytest.mark.parametrize(
    "tokens",
    [
        {},
        {"input": True, "cache": {"read": 3, "write": 0}},
        {"input": 7, "cache": {"read": -1, "write": 0}},
        {"input": 0, "cache": {"read": 0, "write": 0}},
    ],
)
def test_unusable_token_breakdown_does_not_claim_a_measurement(api, tokens):
    replies, _, _ = api
    replies["session.message.list"]["data"] = [
        {**completed_request(), "tokens": tokens},
        completed_request(),
    ]
    assert read_context_usage(REF) is None


def test_conflicting_limits_for_the_measured_model_are_unknown(api):
    replies, _, _ = api
    replies["model.list"]["data"].append({**ROUTE, "limit": {"input": 200_000}})
    assert read_context_usage(REF) is None


def test_limits_from_default_location_are_not_reused_for_a_worker(api):
    replies, _, _ = api
    replies["model.list"]["location"] = {"directory": None}
    assert read_context_usage(REF) is None


@pytest.mark.parametrize("ref", ["ses_&bad", "3f8a2b1c-9d4e-4f7a-8e2b-5c6d9a1b4e7f"])
def test_only_valid_opencode_refs_reach_the_api(api, ref):
    _, calls, _ = api
    assert read_context_usage(ref) is None
    assert calls == []


def test_api_timeout_is_an_unknown_reading(monkeypatch):
    def timed_out(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(session_context.subprocess, "run", timed_out)
    assert read_context_usage(REF) is None


@pytest.mark.skipif(os.name != "nt", reason="only Windows can use the npm batch shim")
def test_model_location_with_shell_syntax_is_not_sent_to_batch_shim(monkeypatch):
    monkeypatch.setattr(
        session_context,
        "resolve_command",
        lambda args: ["cmd.exe", "/c", "opencode.cmd", *args[1:]],
    )
    monkeypatch.setattr(
        session_context.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("launched batch shim"),
    )
    assert session_context._opencode_get("model.list", "location[directory]=C:\\R&D") is None
