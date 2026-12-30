"""Shared fixtures: a real store, a minted token, and a client wired to both."""

from __future__ import annotations

import os
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Callable

import apart  # First: it guards the real folder before anything else can ask for it.
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from fastmcp.server.auth.providers.jwt import JWTVerifier

from einherjar.app import build_app
from einherjar.configuration.config import Config
from einherjar.data.repository import FleetRepository

ISSUER = "https://auth.example/oidc"
RESOURCE = "https://einherjar.example/mcp"
PG = os.getenv("EINHERJAR_PG_TEST_URL")
CONTENT_ROOT = Path(
    os.environ.get(
        "EINHERJAR_CONTENT_ROOT",
        str(Path(__file__).resolve().parents[1] / "agent-memory-fleet"),
    )
)


@pytest.fixture
def own_folder(tmp_path: Path) -> Path:
    """The config folder of this test. What ends workers takes it from here, never from the
    environment, which a test can change and which is put back only after the clean-up."""
    return tmp_path / "config"


@pytest.fixture(autouse=True)
def no_real_claude(isolated_config: None, own_folder: Path, monkeypatch: pytest.MonkeyPatch):
    """A worker opened by a test is the stand-in, and none is left open after the test."""
    from einherjar_cli.keeper import turns

    apart.check()
    fake = [sys.executable, str(Path(__file__).with_name("fake_claude.py"))]
    # Nor does a keeper put an icon on the desktop.
    own_folder.mkdir(parents=True, exist_ok=True)
    (own_folder / "no-tray").touch()
    monkeypatch.setattr(turns, "resolve_worker_command", lambda argv: [*fake, *argv[1:]])
    yield
    apart.end_workers(own_folder)


@pytest.fixture(autouse=True)
def isolated_config(own_folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test gets its own machine id, token store and pending buffer.

    The platform markers and ``XDG_CONFIG_HOME`` are cleared as well: a suite that reads the
    developer's environment (this one runs inside OpenCode, CI does not) can pass locally and fail
    in CI for a reason that has nothing to do with the code.
    """
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(own_folder))
    for variable in ("EINHERJAR_PLATFORM", "AI_AGENT", "OPENCODE", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture(autouse=True)
def no_platform_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may ask a real platform for a session.

    ``ensure_session`` reaches OpenCode's HTTP API, so a test that sets ``EINHERJAR_PLATFORM``
    would otherwise create real sessions on the developer's machine — measured: one suite run left
    six of them. The tests that pin the wiring replace this with their own recorder.
    """
    monkeypatch.setattr("einherjar_cli.cli.create_session", lambda *args, **kwargs: None)
    monkeypatch.setattr("einherjar_cli.cli.worker_tray_wait", lambda *given: nullcontext())


@pytest.fixture(scope="session")
def keypair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private, public


@pytest.fixture()
def mint(keypair: tuple[bytes, bytes]) -> Callable[..., str]:
    private, _ = keypair

    def _mint(sub: str, *, audience: str = RESOURCE) -> str:
        now = int(time.time())
        return jwt.encode(
            {
                "iss": ISSUER,
                "sub": sub,
                "aud": audience,
                "iat": now,
                "exp": now + 300,
            },
            private,
            algorithm="RS256",
        )

    return _mint


@pytest.fixture()
def repository() -> FleetRepository:
    if not PG:
        pytest.skip("no EINHERJAR_PG_TEST_URL")
    repo = FleetRepository(db_url=PG)
    repo.ensure_schema()
    return repo


@pytest.fixture()
def content_root() -> Path:
    if not (CONTENT_ROOT / "procedures").is_dir():
        pytest.skip(f"no content checkout at {CONTENT_ROOT}")
    return CONTENT_ROOT


@pytest.fixture()
def client(
    keypair: tuple[bytes, bytes],
    repository: FleetRepository,
    content_root: Path,
) -> TestClient:
    _, public = keypair
    verifier = JWTVerifier(
        public_key=public,
        issuer=ISSUER,
        audience=RESOURCE,
        algorithm="RS256",
    )
    config = Config(
        db_url=PG or "",
        logto_endpoint="https://auth.example",
        public_base_url="https://einherjar.example",
        content_root=content_root,
    )
    app = build_app(
        config,
        auth=None,
        verifier=verifier,
        repository=repository,
    )
    return TestClient(app)
