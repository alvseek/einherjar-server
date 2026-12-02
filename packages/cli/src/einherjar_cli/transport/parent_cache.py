"""Fail-closed adapter for the measured OpenCode parent-cache route.

The scheduler owns timing and interprocess coordination. This module never starts a
worker or persists prompts, replies, credentials, or adapter observations.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from einherjar_cli.transport.adapters import resolve_command

PROMPT = (
    "This is an automated prompt just to keep the prompt cache warm. "
    "Please don't respond to this prompt."
)
_MODEL = {"providerID": "openai", "id": "gpt-6.2-sol", "variant": "medium"}
_REF = re.compile(r"^ses_[A-Za-z0-9_-]+$")
_INTERVAL = 25 * 60.0
_LIFETIME = 30 * 60.0


@dataclass(frozen=True)
class ParentActivity:
    request_id: str
    requested_at: float
    interval: float
    lifetime: float
    safe: bool


class ParentUnavailable(Exception):
    """The local OpenCode connection could not be read yet."""


def _number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _service_url(info: object) -> str | None:
    if not isinstance(info, dict) or info.get("version") != "2.4.2":
        return None
    urls = info.get("urls")
    if not isinstance(urls, list) or len(urls) != 1 or not isinstance(urls[0], str):
        return None
    try:
        url = urlsplit(urls[0])
        if (
            url.scheme != "http"
            or url.hostname not in ("127.0.0.1", "::1")
            or not url.port
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            return None
    except ValueError:
        return None
    return urls[0].rstrip("/")


def _config_eligible(config: object) -> bool:
    if not isinstance(config, list) or not config:
        return False
    for entry in config:
        if not isinstance(entry, dict):
            return False
        if entry.get("type") == "directory":
            continue
        if entry.get("type") != "document":
            return False
        info = entry.get("info")
        if not isinstance(info, dict) or info.get("warming", False) is not False:
            return False
        providers = info.get("providers", {})
        if not isinstance(providers, dict):
            return False
        provider = providers.get("openai", {})
        if not isinstance(provider, dict) or set(provider) - {"models", "name"}:
            return False
        models = provider.get("models", {})
        if not isinstance(models, dict):
            return False
        target = models.get("gpt-6.2-sol", {})
        if not isinstance(target, dict) or set(target) - {"limit", "name", "cost"}:
            return False
    return True


def _route_eligible(models: object, integrations: object) -> bool:
    if not isinstance(models, dict) or not isinstance(models.get("data"), list):
        return False
    matches = [
        m
        for m in models["data"]
        if isinstance(m, dict) and m.get("providerID") == "openai" and m.get("id") == "gpt-6.2-sol"
    ]
    if len(matches) != 1:
        return False
    model = matches[0]
    if (
        model.get("modelID") != "gpt-6.2-sol"
        or model.get("package") != "@opencode/ai/providers/openai/responses"
        or model.get("enabled") is not True
        or model.get("settings")
        != {
            "compaction": {"type": "summary"},
            "baseURL": "https://api.openai.com/v1",
        }
        or "headers" in model
    ):
        return False
    variants = model.get("variants")
    if not isinstance(variants, list):
        return False
    medium = [v for v in variants if isinstance(v, dict) and v.get("id") == "medium"]
    if len(medium) != 1 or medium[0].get("settings") != {
        "reasoningEffort": "medium",
        "reasoningSummary": "auto",
        "include": ["reasoning.encrypted_content"],
    }:
        return False
    if not isinstance(integrations, dict) or not isinstance(integrations.get("data"), list):
        return False
    providers = [p for p in integrations["data"] if isinstance(p, dict) and p.get("id") == "openai"]
    if len(providers) != 1:
        return False
    connections = providers[0].get("connections")
    return (
        isinstance(connections, list)
        and len(connections) == 1
        and isinstance(connections[0], dict)
        and connections[0].get("type") == "credential"
        and connections[0].get("method") == "oauth"
        and isinstance(connections[0].get("id"), str)
        and bool(connections[0]["id"])
    )


def _environment_eligible() -> bool:
    for key, value in os.environ.items():
        name = key.upper()
        if not value:
            continue
        if name in {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENCODE_PASSWORD"}:
            return False
        if name.startswith(("OPENCODE_", "OPENAI_")) and any(
            word in name for word in ("CACHE", "WARM", "RETENTION")
        ):
            return False
    return True


class OpenCodeParent:
    def __init__(self, ref: str, service_url: str, workspace: Path, stop: threading.Event):
        self.ref = ref
        self.service_url = service_url
        self.workspace = workspace
        self.stop = stop
        self.key = f"{service_url}|{ref}"
        self._last: ParentActivity | None = None

    def _command(
        self, args: list[str], timeout: float, *, before_send: Callable[[], bool] | None = None
    ) -> str | None:
        if self.stop.is_set():
            return None
        try:
            argv = resolve_command(["opencode", *args])
            if os.name == "nt" and Path(argv[0]).name.lower() == "cmd.exe":
                # The npm .cmd shim adds a second cmd.exe expansion.
                argv = [arg.replace("&", "^^^&") for arg in argv]
            if self.stop.is_set():
                return None
            if before_send is not None and not before_send():
                return None
            result = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", timeout=timeout
            )
            return result.stdout if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
            return None

    def _api(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        before_send: Callable[[], bool] | None = None,
    ) -> object:
        args = ["api", method, path]
        if body is not None:
            args += ["--data", json.dumps(body)]
        text = self._command(args, 120 if body is not None else 15, before_send=before_send)
        if text is None:
            return None
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            return None

    def _session(self) -> dict | None:
        response = self._api("get", f"/api/session/{self.ref}")
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict) or data.get("id") != self.ref or data.get("model") != _MODEL:
            return None
        location = data.get("location")
        directory = location.get("directory") if isinstance(location, dict) else None
        if not isinstance(directory, str) or not directory:
            return None
        try:
            if Path(directory).resolve() != self.workspace:
                return None
        except (OSError, ValueError, RuntimeError):
            return None
        return data

    def observe(self) -> ParentActivity | None:
        self._last = None
        if self.stop.is_set() or not _environment_eligible():
            return None
        if _service_url(self._api("get", "/api/info")) != self.service_url:
            return None
        session = self._session()
        if session is None:
            return None
        if not _config_eligible(self._api("get", "/api/config")):
            return None
        if not _route_eligible(
            self._api("get", "/api/model"), self._api("get", "/api/integration")
        ):
            return None
        response = self._api(
            "get", f"/api/session/{self.ref}/message?type=assistant&limit=1&order=desc"
        )
        messages = response.get("data") if isinstance(response, dict) else None
        if (
            not isinstance(messages, list)
            or len(messages) != 1
            or not isinstance(messages[0], dict)
        ):
            return None
        message = messages[0]
        stamp = message.get("time")
        session_time = session.get("time")
        if (
            message.get("type") != "assistant"
            or message.get("model") != _MODEL
            or not isinstance(message.get("id"), str)
            or not message["id"]
            or not isinstance(stamp, dict)
            or not _number(stamp.get("created"))
            or stamp["created"] <= 0
            or stamp["created"] > time.time() * 1000
            or not isinstance(session_time, dict)
            or not _number(session_time.get("busy"))
        ):
            return None
        active_response = self._api("get", "/api/session/active")
        active = active_response.get("data") if isinstance(active_response, dict) else None
        if not isinstance(active, dict):
            return None
        # A running shell is not necessarily this worker's wait. Do not infer ownership.
        safe = self.ref not in active
        if safe:
            if (
                not _number(session_time.get("idle"))
                or session_time["busy"] > stamp["created"]
                or not _number(stamp.get("streamed"))
                or not _number(stamp.get("completed"))
                or not (
                    stamp["created"]
                    <= stamp["streamed"]
                    <= stamp["completed"]
                    <= session_time["idle"]
                )
                or message.get("finish") != "stop"
                or message.get("error") is not None
                or message.get("retry") is not None
            ):
                return None
            # A type-filtered assistant query alone hides later compaction, user,
            # model-selection and other messages. Only the observed final assistant
            # followed by the harness idle marker is a proven ordinary idle turn.
            latest_response = self._api(
                "get", f"/api/session/{self.ref}/message?limit=2&order=desc"
            )
            latest = latest_response.get("data") if isinstance(latest_response, dict) else None
            if (
                not isinstance(latest, list)
                or len(latest) != 2
                or not isinstance(latest[0], dict)
                or latest[0].get("type") != "idle"
                or not isinstance(latest[1], dict)
                or latest[1].get("id") != message["id"]
                or latest[1].get("type") != "assistant"
            ):
                return None
            # Detect a turn starting while the earlier API calls were in progress.
            again = self._session()
            if again is None or again.get("time") != session_time:
                return None
            check = self._api("get", "/api/session/active")
            if not isinstance(check, dict) or not isinstance(check.get("data"), dict):
                return None
            if self.ref in check["data"]:
                safe = False
        activity = ParentActivity(
            message["id"], stamp["created"] / 1000, _INTERVAL, _LIFETIME, safe
        )
        self._last = activity
        return activity

    def warm(self, reserve_send: Callable[[], bool]) -> bool:
        previous = self._last
        if previous is None or not previous.safe or self.stop.is_set():
            return False
        current = self.observe()
        if current != previous or not current.safe or self.stop.is_set():
            return False
        response = self._api(
            "post",
            f"/api/session/{self.ref}/generate",
            {"prompt": PROMPT},
            before_send=reserve_send,
        )
        data = response.get("data") if isinstance(response, dict) else None
        tokens = data.get("tokens") if isinstance(data, dict) else None
        cache = tokens.get("cache") if isinstance(tokens, dict) else None
        return bool(
            isinstance(tokens, dict)
            and all(_number(tokens.get(k)) for k in ("input", "output", "reasoning"))
            and isinstance(cache, dict)
            and _number(cache.get("read"))
            and cache["read"] > 0
            and _number(cache.get("write"))
            and cache["read"] >= cache["write"]
        )


def discover_parent(stop: threading.Event) -> OpenCodeParent | None:
    ref = os.environ.get("OPENCODE_SESSION_ID", "")
    in_opencode = os.environ.get("OPENCODE") == "1" or os.environ.get("AI_AGENT") == "opencode"
    in_claude = os.environ.get("CLAUDECODE") == "1"
    if stop.is_set() or not in_opencode or in_claude or not _REF.fullmatch(ref):
        return None
    if not _environment_eligible():
        return None
    try:
        workspace = Path.cwd().resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    candidate = OpenCodeParent(ref, "", workspace, stop)
    version = candidate._command(["--version"], 15)
    if version is None:
        raise ParentUnavailable
    if version.strip().removeprefix("opencode v") != "2.3.0":
        return None
    info = candidate._api("get", "/api/info")
    if info is None:
        raise ParentUnavailable
    service = _service_url(info)
    if service is None:
        return None
    # The scheduler retries activity and route observations during the worker wait.
    return OpenCodeParent(ref, service, workspace, stop)
