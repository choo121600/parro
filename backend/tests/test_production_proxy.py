"""Opt-in, isolated black-box check of the built production images and TLS proxy."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("PARRO_RUN_PRODUCTION_PROXY") != "1",
    reason="set PARRO_RUN_PRODUCTION_PROXY=1 to run the isolated Docker/TLS probe",
)

_APP_DOMAIN = "app.example.test"
_MEDIA_DOMAIN = "media.example.test"
_ACME_EMAIL = "operator@example.test"
_BACKEND_IMAGE = "parro-production-backend"
_FRONTEND_IMAGE = "parro-production-frontend"
_LABEL = "parro.production-probe"
_ROOT_CERT = "/data/caddy/pki/authorities/local/root.crt"
_ASSET_PATTERN = re.compile(r"(?:src|href)=['\"](/assets/[^'\"]+\.js)['\"]")


@dataclass(frozen=True)
class _Response:
    status: int
    headers: dict[str, str]
    body: bytes


def _safe(text: str, secrets: tuple[str, ...]) -> str:
    for secret in sorted((secret for secret in secrets if secret), key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return text


def _run(
    command: list[str],
    *,
    timeout: float = 20,
    input_bytes: bytes | None = None,
    secrets: tuple[str, ...] = (),
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(
            command,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        if not check:
            return subprocess.CompletedProcess(command, 1, b"", b"command unavailable or timed out")
        if isinstance(error, subprocess.TimeoutExpired):
            detail = f"command timed out after {timeout:g} seconds"
        else:
            detail = f"{type(error).__name__}: {getattr(error, 'strerror', 'command failed')}"
        detail = _safe(detail, secrets)
        raise AssertionError(f"isolated production probe command failed: {detail}") from None
    if check and result.returncode:
        output = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")
        detail = _safe(output.strip(), secrets)
        raise AssertionError(f"isolated production probe command failed: {detail}")
    return result


def _docker(arguments: list[str], **options) -> subprocess.CompletedProcess[bytes]:
    return _run(["docker", *arguments], **options)


def _headers(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in raw.splitlines():
        if line.startswith("HTTP/"):
            result = {}
        elif ":" in line:
            name, value = line.split(":", 1)
            result[name.strip().lower()] = value.strip()
    return result


def _curl(
    *,
    path: str,
    port: int,
    ca_file: Path,
    temp_dir: Path,
    label: str,
    headers: tuple[str, ...] = (),
    method: str = "GET",
    body: bytes | None = None,
    timeout: float = 12,
    secrets: tuple[str, ...] = (),
) -> _Response:
    response_file = temp_dir / f"{label}.body"
    header_file = temp_dir / f"{label}.headers"
    command = [
        "curl",
        "-q",
        "--silent",
        "--show-error",
        "--noproxy",
        "*",
        "--connect-timeout",
        "3",
        "--max-time",
        str(timeout),
        "--resolve",
        f"{_APP_DOMAIN}:{port}:127.0.0.1",
        "--cacert",
        str(ca_file),
        "-D",
        str(header_file),
        "-o",
        str(response_file),
        "-w",
        "%{http_code}",
    ]
    for header in headers:
        command.extend(("-H", header))
    if body is not None:
        command.extend(("--data-binary", "@-"))
    if method != "GET":
        command.extend(("-X", method))
    command.append(f"https://{_APP_DOMAIN}:{port}{path}")
    result = _run(command, timeout=timeout + 3, input_bytes=body, secrets=secrets)
    status_text = result.stdout.decode("ascii", "replace").strip()
    assert status_text.isdecimal(), "curl returned no HTTP status"
    raw_headers = header_file.read_text(encoding="latin-1") if header_file.exists() else ""
    response_body = response_file.read_bytes() if response_file.exists() else b""
    return _Response(int(status_text), _headers(raw_headers), response_body)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _container_state(name: str, secrets: tuple[str, ...]) -> str:
    result = _docker(["inspect", "--format", "{{.State.Status}}", name], check=False, secrets=secrets)
    return result.stdout.decode("utf-8", "replace").strip()


def _container_logs(name: str, secrets: tuple[str, ...]) -> str:
    result = _docker(["logs", "--tail", "50", name], check=False, secrets=secrets)
    output = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")
    return _safe(output.strip(), secrets)


def _wait_backend(name: str, secrets: tuple[str, ...]) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        result = _docker(
            [
                "exec",
                name,
                "python",
                "-c",
                "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).close()",
            ],
            timeout=5,
            check=False,
            secrets=secrets,
        )
        if result.returncode == 0:
            return
        if _container_state(name, secrets) not in ("running", "restarting"):
            break
        time.sleep(0.5)
    raise AssertionError(f"isolated backend did not become live; logs: {_container_logs(name, secrets)}")


def _wait_ca(name: str, cert_path: Path, secrets: tuple[str, ...]) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        result = _docker(["exec", name, "test", "-s", _ROOT_CERT], timeout=5, check=False, secrets=secrets)
        if result.returncode == 0:
            certificate = _docker(["exec", name, "cat", _ROOT_CERT], timeout=5, secrets=secrets)
            cert_path.write_bytes(certificate.stdout)
            if cert_path.is_file() and cert_path.stat().st_size:
                return
        if _container_state(name, secrets) not in ("running", "restarting"):
            break
        time.sleep(0.25)
    raise AssertionError(f"isolated Caddy did not create its local CA; logs: {_container_logs(name, secrets)}")


def _wait_tls_root(
    *,
    proxy_name: str,
    port: int,
    cert_path: Path,
    temp_dir: Path,
    secrets: tuple[str, ...],
) -> None:
    deadline = time.monotonic() + 45
    last_status = "no TLS response"
    while time.monotonic() < deadline:
        try:
            response = _curl(
                path="/",
                port=port,
                ca_file=cert_path,
                temp_dir=temp_dir,
                label="readiness",
                timeout=4,
                secrets=secrets,
            )
            last_status = f"HTTP {response.status}; Location={response.headers.get('location', '<missing>')}"
            if response.status == 302 and response.headers.get("location") == "/organizer/":
                return
        except AssertionError as error:
            last_status = _safe(str(error), secrets)
        if _container_state(proxy_name, secrets) not in ("running", "restarting"):
            break
        time.sleep(0.5)
    raise AssertionError(
        f"isolated TLS/root readiness failed ({last_status}); logs: {_container_logs(proxy_name, secrets)}"
    )


def _assert_security_headers(response: _Response) -> None:
    assert response.headers.get("strict-transport-security", "").startswith("max-age=31536000")
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("referrer-policy") == "no-referrer"
    assert response.headers.get("x-frame-options") == "DENY"
    assert "microphone" in response.headers.get("permissions-policy", "")


def _websocket_denied(port: int, ca_file: Path) -> None:
    import websockets

    async def handshake() -> int:
        context = ssl.create_default_context(cafile=str(ca_file))
        options = {
            "origin": f"https://{_APP_DOMAIN}:{port}",
            "ssl": context,
            "host": "127.0.0.1",
            "port": port,
            "open_timeout": 8,
            "additional_headers": {"X-Parro-Role": "audience"},
            "proxy": None,
        }
        uri = f"wss://{_APP_DOMAIN}:{port}/api/rooms/probe/stream?role=audience&language=en"
        try:
            async with websockets.connect(uri, **options):
                return 101
        except Exception as error:
            status = getattr(error, "status_code", None)
            if status is None:
                status = getattr(getattr(error, "response", None), "status_code", None)
            if status is None:
                raise AssertionError(f"WebSocket TLS/auth probe failed ({type(error).__name__})") from None
            return status

    assert asyncio.run(handshake()) == 403


def _run_production_proxy_probe(tmp_path: Path, environment: dict[str, str]) -> None:
    port = _free_port()
    environment.update(
        {
            "PARRO_APP_DOMAIN": _APP_DOMAIN,
            "PARRO_MEDIA_DOMAIN": _MEDIA_DOMAIN,
            "PARRO_PUBLIC_URL": f"https://{_APP_DOMAIN}:{port}",
            "PARRO_LIVEKIT_PUBLIC_URL": f"wss://{_MEDIA_DOMAIN}:{port}",
            "PARRO_TURN_CERT_DIRECTORY": "/tmp/probe-turn-certs",
            "DATABASE_URL": "sqlite+aiosqlite:////data/parro.db",
            "PARRO_DB_PATH": "/data/parro.db",
            "LIVEKIT_URL": "ws://livekit:7880",
        }
    )
    secret_values = tuple(environment.values()) + ("not-used-in-validation",)
    token = uuid.uuid4().hex
    network_name = f"parro-production-probe-{token}"
    backend_name = f"parro-production-probe-{token}-backend"
    proxy_name = f"parro-production-probe-{token}-proxy"

    for image in (_BACKEND_IMAGE, _FRONTEND_IMAGE):
        _docker(["image", "inspect", image], timeout=15, secrets=secret_values)

    backend_env = tmp_path / "backend.env"
    backend_env.write_text(
        "".join(f"{key}={value}\n" for key, value in environment.items()),
        encoding="utf-8",
    )
    backend_env.chmod(0o600)
    caddy_config = tmp_path / "Caddyfile"
    source_config = Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile"
    lines = source_config.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "{":
        raise AssertionError("production Caddyfile has no leading global options block")
    lines.insert(1, "\tlocal_certs")
    caddy_config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    proxy_env = tmp_path / "proxy.env"
    proxy_env.write_text(
        f"PARRO_APP_DOMAIN={_APP_DOMAIN}\nPARRO_MEDIA_DOMAIN={_MEDIA_DOMAIN}\n"
        f"PARRO_TURN_DOMAIN={environment['PARRO_TURN_DOMAIN']}\nACME_EMAIL={_ACME_EMAIL}\n"
        f"PARRO_PUBLIC_URL={environment['PARRO_PUBLIC_URL']}\n",
        encoding="utf-8",
    )
    proxy_env.chmod(0o600)

    try:
        _docker(
            ["network", "create", "--label", f"{_LABEL}={token}", network_name],
            timeout=15,
            secrets=secret_values,
        )
        _docker(
            [
                "run",
                "--detach",
                "--name",
                backend_name,
                "--label",
                f"{_LABEL}={token}",
                "--network",
                network_name,
                "--network-alias",
                "backend",
                "--tmpfs",
                "/data:rw,nosuid,nodev,size=32m",
                "--env-file",
                str(backend_env),
                _BACKEND_IMAGE,
                "python",
                "-m",
                "app.production",
            ],
            timeout=30,
            secrets=secret_values,
        )
        _wait_backend(backend_name, secret_values)

        _docker(
            [
                "run",
                "--detach",
                "--name",
                proxy_name,
                "--label",
                f"{_LABEL}={token}",
                "--network",
                network_name,
                "--publish",
                f"127.0.0.1:{port}:443/tcp",
                "--tmpfs",
                "/data:rw,nosuid,nodev,size=64m",
                "--tmpfs",
                "/config:rw,nosuid,nodev,size=16m",
                "--mount",
                f"type=bind,source={caddy_config},target=/etc/caddy/Caddyfile,readonly",
                "--env-file",
                str(proxy_env),
                _FRONTEND_IMAGE,
            ],
            timeout=30,
            secrets=secret_values,
        )
        ca_file = tmp_path / "root.crt"
        _wait_ca(proxy_name, ca_file, secret_values)
        _wait_tls_root(
            proxy_name=proxy_name,
            port=port,
            cert_path=ca_file,
            temp_dir=tmp_path,
            secrets=secret_values,
        )

        root = _curl(path="/", port=port, ca_file=ca_file, temp_dir=tmp_path, label="root", secrets=secret_values)
        assert root.status == 302
        assert root.headers.get("location") == "/organizer/"
        _assert_security_headers(root)

        # The same site reached under another address (here: without the public port) moves to the public URL.
        other = _curl(path="/speaker/?room=r1", port=port, ca_file=ca_file, temp_dir=tmp_path, label="other-address",
                      headers=(f"Host: {_APP_DOMAIN}",), secrets=secret_values)
        assert other.status == 308
        assert other.headers.get("location") == f"https://{_APP_DOMAIN}:{port}/speaker/?room=r1"

        pages = (
            ("/organizer/", "Parro — Organizer / Admin"),
            ("/speaker/", "Parro — Speaker"),
            ("/audience/", "Parro — Audience"),
        )
        hashed_asset: str | None = None
        for index, (path, title) in enumerate(pages):
            response = _curl(
                path=path,
                port=port,
                ca_file=ca_file,
                temp_dir=tmp_path,
                label=f"role-{index}",
                secrets=secret_values,
            )
            assert response.status == 200
            assert "text/html" in response.headers.get("content-type", "")
            assert title.encode("utf-8") in response.body
            _assert_security_headers(response)
            if hashed_asset is None:
                match = _ASSET_PATTERN.search(response.body.decode("utf-8", "replace"))
                if match:
                    hashed_asset = match.group(1)
        assert hashed_asset is not None, "built role pages do not reference a JavaScript asset"

        asset = _curl(
            path=hashed_asset,
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="asset",
            secrets=secret_values,
        )
        assert asset.status == 200
        assert "immutable" in asset.headers.get("cache-control", "")

        compressed = _curl(
            path=hashed_asset,
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="gzip",
            headers=("Accept-Encoding: gzip",),
            secrets=secret_values,
        )
        assert compressed.status == 200
        assert compressed.headers.get("content-encoding") == "gzip"
        assert gzip.decompress(compressed.body) == asset.body

        worklet = _curl(
            path="/pcm-worklet.js",
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="worklet",
            secrets=secret_values,
        )
        assert worklet.status == 200
        assert worklet.headers.get("cache-control") == "no-cache"
        assert b"registerProcessor" in worklet.body

        unauthenticated = _curl(
            path="/api/events",
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="unauthenticated",
            headers=("X-Parro-Role: admin",),
            secrets=secret_values,
        )
        assert unauthenticated.status == 401
        assert unauthenticated.headers.get("cache-control") == "no-store"

        login_body = json.dumps(
            {"username": environment["PARRO_ADMIN_USERNAME"], "password": "not-used-in-validation"}
        ).encode("utf-8")
        login = _curl(
            path="/api/admin/login",
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="login",
            headers=("Content-Type: application/json", f"Origin: https://{_APP_DOMAIN}:{port}"),
            method="POST",
            body=login_body,
            secrets=secret_values,
        )
        assert login.status == 200
        cookie = login.headers.get("set-cookie", "")
        cookie_parts = [part.strip().lower() for part in cookie.split(";")[1:]]
        assert cookie.split(";", 1)[0].startswith("parro_admin_session=")
        assert "secure" in cookie_parts
        assert "httponly" in cookie_parts
        assert "samesite=strict" in cookie_parts

        authenticated = _curl(
            path="/api/events",
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="authenticated",
            headers=("X-Parro-Role: admin", f"Cookie: {cookie.split(';', 1)[0]}"),
            secrets=secret_values,
        )
        assert authenticated.status == 200
        assert json.loads(authenticated.body) == []

        bad_origin = _curl(
            path="/api/admin/login",
            port=port,
            ca_file=ca_file,
            temp_dir=tmp_path,
            label="bad-origin",
            headers=("Content-Type: application/json", "Origin: https://attacker.example.test"),
            method="POST",
            body=login_body,
            secrets=secret_values,
        )
        assert bad_origin.status == 403
        _websocket_denied(port, ca_file)
    finally:
        container_ids = _docker(
            ["ps", "--all", "--quiet", "--filter", f"label={_LABEL}={token}"],
            check=False,
            secrets=secret_values,
        )
        for container_id in container_ids.stdout.decode("ascii", "replace").split():
            _docker(["rm", "--force", container_id], timeout=15, check=False, secrets=secret_values)
        network_ids = _docker(
            ["network", "ls", "--quiet", "--filter", f"label={_LABEL}={token}"],
            check=False,
            secrets=secret_values,
        )
        for network_id in network_ids.stdout.decode("ascii", "replace").split():
            _docker(["network", "rm", network_id], timeout=15, check=False, secrets=secret_values)


def test_production_images_through_isolated_local_tls_proxy():
    if os.environ.get("PARRO_RUN_PRODUCTION_PROXY") != "1":
        pytest.skip("set PARRO_RUN_PRODUCTION_PROXY=1 to run the isolated Docker/TLS probe")
    from tests.test_production import valid_environment

    with tempfile.TemporaryDirectory(prefix="parro-production-probe-") as temp_dir:
        _run_production_proxy_probe(Path(temp_dir), valid_environment())
