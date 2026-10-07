from __future__ import annotations

from collections.abc import Mapping

import pytest
from argon2 import PasswordHasher, Type

from app.production import ProductionConfigError, main, validate_environment


_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)


def valid_environment() -> dict[str, str]:
    return {
        "PARRO_APP_DOMAIN": "app.example.test",
        "PARRO_MEDIA_DOMAIN": "media.example.test",
        "PARRO_TURN_DOMAIN": "turn.example.test",
        "PARRO_PUBLIC_URL": "https://app.example.test",
        "PARRO_LIVEKIT_PUBLIC_URL": "wss://media.example.test",
        "PARRO_PUBLIC_IP": "8.8.8.8",
        "PARRO_SQLITE_VOLUME": "parro_parro-sqlite",
        "PARRO_TURN_CERT_DIRECTORY": "/srv/parro/turn-certs",
        "ACME_EMAIL": "operator@example.test",
        "PARRO_ADMIN_USERNAME": "operator",
        "PARRO_ADMIN_PASSWORD_HASH": _PASSWORD_HASHER.hash("not-used-in-validation"),
        "OPENAI_API_KEY": "example-provider-key-not-used-in-validation",
        "LIVEKIT_API_KEY": "API123456789012345678",
        "LIVEKIT_API_SECRET": "s" * 32,
    }


def test_accepts_complete_production_configuration_without_network_access():
    config = validate_environment(valid_environment())

    assert config.public_url == "https://app.example.test"
    assert config.livekit_public_url == "wss://media.example.test"
    assert config.public_ip == "8.8.8.8"
    assert config.sqlite_volume == "parro_parro-sqlite"
    assert (config.http_port, config.https_port) == (43080, 43443)
    assert (config.rtc_tcp_port, config.rtc_udp_port) == (43781, 43782)
    assert (config.turn_udp_port, config.turn_tls_port) == (43784, 43785)
    assert "s" * 32 not in repr(config)


def test_accepts_optional_extra_administrators():
    environ = valid_environment()
    environ["PARRO_EXTRA_ADMINS"] = (
        f"airflowkrug:{_PASSWORD_HASHER.hash('one')};second:{_PASSWORD_HASHER.hash('two')}"
    )

    validate_environment(environ)


def test_public_origins_accept_independent_external_ports():
    environ = valid_environment()
    environ["PARRO_PUBLIC_URL"] = "https://app.example.test:8443"
    environ["PARRO_LIVEKIT_PUBLIC_URL"] = "wss://media.example.test:9443"

    config = validate_environment(environ)

    assert config.public_url == environ["PARRO_PUBLIC_URL"]
    assert config.livekit_public_url == environ["PARRO_LIVEKIT_PUBLIC_URL"]


def test_rejects_valid_but_understrength_argon2id_hash():
    environ = valid_environment()
    environ["PARRO_ADMIN_PASSWORD_HASH"] = PasswordHasher(
        time_cost=1, memory_cost=8, parallelism=1,
    ).hash("test-only-understrength-password")
    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)
    assert "PARRO_ADMIN_PASSWORD_HASH" in raised.value.fields


@pytest.mark.parametrize("field", [
    "PARRO_HTTP_PORT", "PARRO_HTTPS_PORT", "PARRO_RTC_TCP_PORT",
    "PARRO_RTC_UDP_PORT", "PARRO_TURN_UDP_PORT", "PARRO_TURN_TLS_PORT",
])
@pytest.mark.parametrize("value", ["04443", "9" * 5000])
def test_rejects_noncanonical_or_oversized_ports_safely(field, value):
    environ = valid_environment()
    environ[field] = value
    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)
    assert field in raised.value.fields


def test_public_origins_normalize_default_ports_and_root_slashes():
    environ = valid_environment()
    environ["PARRO_PUBLIC_URL"] = "https://app.example.test:443/"
    environ["PARRO_LIVEKIT_PUBLIC_URL"] = "wss://media.example.test:443/"

    config = validate_environment(environ)

    assert config.public_url == "https://app.example.test"
    assert config.livekit_public_url == "wss://media.example.test"


def test_missing_values_report_field_names_without_values():
    secret_marker = "must-not-appear-in-errors"
    with pytest.raises(ProductionConfigError) as raised:
        validate_environment({"LIVEKIT_API_SECRET": secret_marker})

    assert "PARRO_PUBLIC_URL" in str(raised.value)
    assert "PARRO_ADMIN_PASSWORD_HASH" in str(raised.value)
    assert secret_marker not in str(raised.value)


def test_entrypoint_rejects_invalid_credentials_without_printing_values(monkeypatch, capsys):
    environ = valid_environment()
    secret_marker = "invalid-secret-value-that-must-not-leak\n"
    environ["LIVEKIT_API_SECRET"] = secret_marker
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(SystemExit) as raised:
        main()

    output = capsys.readouterr().err
    assert raised.value.code == 2
    assert "LIVEKIT_API_SECRET" in output
    assert secret_marker not in output


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PARRO_PUBLIC_URL", "http://app.example.test"),
        ("PARRO_PUBLIC_URL", "https://other.example.test"),
        ("PARRO_PUBLIC_URL", "https://user@app.example.test"),
        ("PARRO_PUBLIC_URL", "https://app.example.test/unexpected/path"),
        ("PARRO_PUBLIC_URL", "https://app.example.test?"),
        ("PARRO_PUBLIC_URL", "https://app.example.test:0"),
        ("PARRO_LIVEKIT_PUBLIC_URL", "ws://media.example.test"),
        ("PARRO_LIVEKIT_PUBLIC_URL", "wss://other.example.test"),
        ("PARRO_LIVEKIT_PUBLIC_URL", "wss://media.example.test/rtc"),
    ],
)
def test_rejects_insecure_or_non_origin_public_urls(field: str, value: str):
    environ = valid_environment()
    environ[field] = value

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert field in raised.value.fields


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PARRO_APP_DOMAIN", "localhost"),
        ("PARRO_APP_DOMAIN", "bad_domain.example.test"),
        ("PARRO_MEDIA_DOMAIN", "app.example.test"),
        ("PARRO_TURN_DOMAIN", "media.example.test"),
    ],
)
def test_rejects_invalid_or_reused_domains(field: str, value: str):
    environ = valid_environment()
    environ[field] = value

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert field in raised.value.fields


@pytest.mark.parametrize("public_ip", ["127.0.0.1", "192.168.1.10", "2001:4860:4860::8888", "not-an-ip"])
def test_rejects_non_public_ipv4_addresses(public_ip: str):
    environ = valid_environment()
    environ["PARRO_PUBLIC_IP"] = public_ip

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert "PARRO_PUBLIC_IP" in raised.value.fields


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PARRO_ADMIN_PASSWORD_HASH", "not-a-hash"),
        (
            "PARRO_ADMIN_PASSWORD_HASH",
            "$argon2id$v=19$m=8,t=1,p=1$!!!!$!!!!",
        ),
        (
            "PARRO_ADMIN_PASSWORD_HASH",
            PasswordHasher(time_cost=1, memory_cost=8, parallelism=1, type=Type.I).hash("example"),
        ),
        ("PARRO_ADMIN_USERNAME", " "),
        ("OPENAI_API_KEY", ""),
        ("PARRO_EXTRA_ADMINS", "no-separator"),
        ("PARRO_EXTRA_ADMINS", "krug:not-a-hash"),
        ("PARRO_EXTRA_ADMINS", "krug:" + PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("weak")),
        ("PARRO_EXTRA_ADMINS", "operator:" + _PASSWORD_HASHER.hash("same username as the primary")),
    ],
)
def test_rejects_missing_or_unsafe_auth_and_provider_configuration(field: str, value: str):
    environ = valid_environment()
    environ[field] = value

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert field in raised.value.fields


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("LIVEKIT_API_KEY", "devkey"),
        ("LIVEKIT_API_KEY", "invalid:key"),
        ("LIVEKIT_API_SECRET", "secret"),
        ("LIVEKIT_API_SECRET", "x" * 31),
        ("LIVEKIT_API_SECRET", "x" * 32 + "\nmalformed: config"),
    ],
)
def test_rejects_development_or_unsafe_livekit_credentials(field: str, value: str):
    environ = valid_environment()
    environ[field] = value

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert field in raised.value.fields
    assert value not in str(raised.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PARRO_HTTP_PORT", "0"),
        ("PARRO_HTTPS_PORT", "65536"),
        ("PARRO_RTC_UDP_PORT", "not-a-port"),
    ],
)
def test_rejects_out_of_range_or_malformed_ports(field: str, value: str):
    environ = valid_environment()
    environ[field] = value

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert field in raised.value.fields


def test_rejects_port_collisions_and_non_external_mount_inputs():
    environ = valid_environment()
    environ["PARRO_TURN_TLS_PORT"] = environ["PARRO_RTC_TCP_PORT"] = "43781"
    environ["PARRO_SQLITE_VOLUME"] = "../dev-volume"
    environ["PARRO_TURN_CERT_DIRECTORY"] = "relative/certs"

    with pytest.raises(ProductionConfigError) as raised:
        validate_environment(environ)

    assert "PARRO_RTC_TCP_PORT" in raised.value.fields
    assert "PARRO_TURN_TLS_PORT" in raised.value.fields
    assert "PARRO_SQLITE_VOLUME" in raised.value.fields
    assert "PARRO_TURN_CERT_DIRECTORY" in raised.value.fields


def test_entrypoint_execs_one_uvicorn_worker_with_bounded_websockets(monkeypatch):
    for name, value in valid_environment().items():
        monkeypatch.setenv(name, value)
    arguments: list[str] = []

    class ExecCalled(Exception):
        pass

    def capture_exec(file: str, argv: list[str], environ: Mapping[str, str]):
        assert file == "uvicorn"
        arguments.extend(argv)
        raise ExecCalled

    monkeypatch.setattr("app.production.os.execvpe", capture_exec)
    with pytest.raises(ExecCalled):
        main()

    assert arguments[arguments.index("--workers") + 1] == "1"
    assert arguments[arguments.index("--ws-max-size") + 1] == "32768"
    assert "--proxy-headers" in arguments
    assert arguments[arguments.index("--forwarded-allow-ips") + 1] == "*"
