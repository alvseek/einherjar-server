"""Read the most recent measured input usage for an OpenCode session."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from einherjar_cli.transport.adapters import is_opencode_session_ref, resolve_command

_MESSAGE_LIMIT = 4
_API_TIMEOUT = 3


@dataclass(frozen=True)
class ContextUsage:
    input_tokens: int
    input_limit: int


def _opencode_get(operation: str, *params: str) -> dict | None:
    args = ["opencode", "api", operation]
    for param in params:
        args.extend(("--param", param))

    try:
        argv = resolve_command(args)
        # A session directory can come from the service. Don't pass shell syntax
        # through the npm batch shim; use an unknown reading for that path.
        if os.name == "nt" and Path(argv[0]).name.lower() == "cmd.exe":
            if any(set(param) & set('%!^&|<>()"\r\n') for param in params):
                return None
        response = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", timeout=_API_TIMEOUT
        )
        if response.returncode != 0:
            return None
        body = json.loads(response.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _latest_request(ref: str) -> dict | None:
    response = _opencode_get(
        "session.message.list",
        f"sessionID={ref}",
        "type=assistant",
        f"limit={_MESSAGE_LIMIT}",
        "order=desc",
    )
    messages = response.get("data") if response else None
    if not isinstance(messages, list):
        return None
    # When an agent checks itself from a tool call, the newest assistant
    # message can still be in flight and have no recorded usage.
    for message in messages:
        if not isinstance(message, dict) or message.get("type") != "assistant":
            continue
        stamp = message.get("time")
        if isinstance(stamp, dict) and stamp.get("completed") and message.get("tokens") is not None:
            return message
    return None


def _input_tokens(tokens: object) -> int | None:
    if not isinstance(tokens, dict) or not isinstance(tokens.get("cache"), dict):
        return None
    cache = tokens["cache"]
    # OpenCode reports uncached input, cached reads and cache writes separately.
    counts = (tokens.get("input"), cache.get("read"), cache.get("write"))
    if any(type(count) is not int or count < 0 for count in counts):
        return None
    return sum(counts) or None


def _effective_limit(limit: object) -> int | None:
    if not isinstance(limit, dict):
        return None
    values = [limit[key] for key in ("input", "context") if key in limit]
    if not values or any(type(value) is not int or value <= 0 for value in values):
        return None
    return min(values)


def _model_limit(ref: str, route: dict) -> int | None:
    provider, model = route.get("providerID"), route.get("id")
    if not isinstance(provider, str) or not provider or not isinstance(model, str) or not model:
        return None

    response = _opencode_get("session.get", f"sessionID={ref}")
    session = response.get("data") if response else None
    if not isinstance(session, dict) or session.get("id") != ref:
        return None
    location = session.get("location")
    directory = location.get("directory") if isinstance(location, dict) else None
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        return None

    # Without an explicit location, model.list uses the service's default
    # directory and can miss the worker project's model overrides.
    response = _opencode_get("model.list", f"location[directory]={directory}")
    location = response.get("location") if response else None
    if not isinstance(location, dict) or not isinstance(location.get("directory"), str):
        return None
    if Path(location["directory"]) != Path(directory):
        return None
    models = response.get("data")
    if not isinstance(models, list):
        return None
    limits = {
        _effective_limit(row.get("limit"))
        for row in models
        if isinstance(row, dict) and row.get("providerID") == provider and row.get("id") == model
    }
    return next(iter(limits)) if len(limits) == 1 else None


def read_context_usage(ref: str) -> ContextUsage | None:
    """Read by exact ref; unsupported sessions and unavailable usage are unknown."""
    if not is_opencode_session_ref(ref):
        return None
    request = _latest_request(ref)
    if request is None or not isinstance(request.get("model"), dict):
        return None
    input_tokens = _input_tokens(request.get("tokens"))
    if input_tokens is None:
        return None
    limit = _model_limit(ref, request["model"])
    return ContextUsage(input_tokens, limit) if limit is not None else None
