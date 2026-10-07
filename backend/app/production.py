"""Fail-closed production configuration validation and ASGI entrypoint."""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.auth import parse_extra_admins


_PORT_FIELDS = {
    "PARRO_HTTP_PORT": "43080",
    "PARRO_HTTPS_PORT": "43443",
    "PARRO_RTC_TCP_PORT": "43781",
    "PARRO_RTC_UDP_PORT": "43782",
    "PARRO_TURN_UDP_PORT": "43784",
    "PARRO_TURN_TLS_PORT": "43785",
}
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SAFE_LIVEKIT_CREDENTIAL = re.compile(r"^[A-Za-z0-9_-]+$")
_EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@([A-Za-z0-9.-]+)$")
_SQLITE_VOLUME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class ProductionConfigError(ValueError):
    """Configuration error that lists names, never environment values."""

    def __init__(self, fields: list[str]):
        self.fields = tuple(dict.fromkeys(fields))
        super().__init__("Invalid production configuration: " + ", ".join(self.fields))


@dataclass(frozen=True, slots=True)
class ProductionConfig:
    app_domain: str
    media_domain: str
    turn_domain: str
    public_url: str
    livekit_public_url: str
    public_ip: str
    sqlite_volume: str
    turn_cert_directory: str
    acme_email: str
    admin_username: str
    admin_password_hash: str = field(repr=False)
    openai_api_key: str = field(repr=False)
    livekit_api_key: str = field(repr=False)
    livekit_api_secret: str = field(repr=False)
    http_port: int
    https_port: int
    rtc_tcp_port: int
    rtc_udp_port: int
    turn_udp_port: int
    turn_tls_port: int


def _dns_name(value: str) -> bool:
    if not value or value != value.lower() or len(value) > 253 or value.endswith("."):
        return False
    labels = value.split(".")
    if len(labels) < 2 or any(len(label) > 63 or not _DNS_LABEL.fullmatch(label) for label in labels):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return True
    return False


def _origin(value: str, scheme: str, domain: str) -> str | None:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != scheme
        or parsed.hostname != domain
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or "?" in value
        or "#" in value
    ):
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    input_authority = domain if port is None else f"{domain}:{port}"
    if parsed.netloc != input_authority:
        return None
    authority = domain if port in (None, 443) else input_authority
    return f"{scheme}://{authority}"


def _strong_password_hash(password_hash: str) -> bool:
    try:
        parameters = extract_parameters(password_hash)
    except (InvalidHashError, TypeError, ValueError):
        return False
    if parameters.type != Type.ID or parameters.memory_cost < 19456 or parameters.time_cost < 2:
        return False
    try:
        PasswordHasher().verify(password_hash, "parro-production-configuration-check")
    except VerifyMismatchError:
        return True
    except (InvalidHashError, VerificationError, TypeError, ValueError):
        return False
    return True


def validate_environment(environ: Mapping[str, str]) -> ProductionConfig:
    """Validate production requirements without network or filesystem access."""
    errors: list[str] = []

    def required(name: str) -> str | None:
        value = environ.get(name)
        if not isinstance(value, str) or not value or value != value.strip():
            errors.append(name)
            return None
        return value

    names = (
        "PARRO_APP_DOMAIN",
        "PARRO_MEDIA_DOMAIN",
        "PARRO_TURN_DOMAIN",
        "PARRO_PUBLIC_URL",
        "PARRO_LIVEKIT_PUBLIC_URL",
        "PARRO_PUBLIC_IP",
        "PARRO_SQLITE_VOLUME",
        "PARRO_TURN_CERT_DIRECTORY",
        "ACME_EMAIL",
        "PARRO_ADMIN_USERNAME",
        "PARRO_ADMIN_PASSWORD_HASH",
        "OPENAI_API_KEY",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
    )
    values = {name: required(name) for name in names}
    port_values: dict[str, int] = {}
    for name, default in _PORT_FIELDS.items():
        raw = environ.get(name, default)
        if not isinstance(raw, str) or len(raw) > 5 or not raw.isascii() or not raw.isdecimal():
            errors.append(name)
            continue
        port = int(raw)
        if not 1 <= port <= 65535 or raw != str(port):
            errors.append(name)
            continue
        port_values[name] = port
    if len(set(port_values.values())) != len(port_values):
        errors.extend(_PORT_FIELDS)

    domains = {name: values[name] for name in ("PARRO_APP_DOMAIN", "PARRO_MEDIA_DOMAIN", "PARRO_TURN_DOMAIN")}
    for name, value in domains.items():
        if value is not None and not _dns_name(value):
            errors.append(name)
    valid_domains = [value for value in domains.values() if value is not None and _dns_name(value)]
    if len(set(valid_domains)) != len(valid_domains):
        errors.extend(name for name, value in domains.items() if value in valid_domains)

    app_domain = values["PARRO_APP_DOMAIN"]
    media_domain = values["PARRO_MEDIA_DOMAIN"]
    if app_domain is not None and _dns_name(app_domain):
        public_url = values["PARRO_PUBLIC_URL"]
        if public_url is not None and _origin(public_url, "https", app_domain) is None:
            errors.append("PARRO_PUBLIC_URL")
    if media_domain is not None and _dns_name(media_domain):
        livekit_public_url = values["PARRO_LIVEKIT_PUBLIC_URL"]
        if livekit_public_url is not None and _origin(livekit_public_url, "wss", media_domain) is None:
            errors.append("PARRO_LIVEKIT_PUBLIC_URL")

    public_ip = values["PARRO_PUBLIC_IP"]
    if public_ip is not None:
        try:
            parsed_ip = ipaddress.ip_address(public_ip)
        except ValueError:
            parsed_ip = None
        if parsed_ip is None or parsed_ip.version != 4 or not parsed_ip.is_global:
            errors.append("PARRO_PUBLIC_IP")

    volume = values["PARRO_SQLITE_VOLUME"]
    if volume is not None and not _SQLITE_VOLUME.fullmatch(volume):
        errors.append("PARRO_SQLITE_VOLUME")
    cert_directory = values["PARRO_TURN_CERT_DIRECTORY"]
    if cert_directory is not None and not os.path.isabs(cert_directory):
        errors.append("PARRO_TURN_CERT_DIRECTORY")

    acme_email = values["ACME_EMAIL"]
    if acme_email is not None:
        match = _EMAIL.fullmatch(acme_email)
        if match is None or not _dns_name(match.group(1)):
            errors.append("ACME_EMAIL")

    username = values["PARRO_ADMIN_USERNAME"]
    if username is not None and (not username.strip() or len(username) > 100):
        errors.append("PARRO_ADMIN_USERNAME")
    password_hash = values["PARRO_ADMIN_PASSWORD_HASH"]
    if password_hash is not None and not _strong_password_hash(password_hash):
        errors.append("PARRO_ADMIN_PASSWORD_HASH")
    try:
        extra_admins = parse_extra_admins(environ.get("PARRO_EXTRA_ADMINS"))
    except ValueError:
        errors.append("PARRO_EXTRA_ADMINS")
    else:
        usernames = [username, *(name for name, _ in extra_admins)]
        if (
            any(not name.strip() or len(name) > 100 for name, _ in extra_admins)
            or len(set(usernames)) != len(usernames)
            or not all(_strong_password_hash(extra_hash) for _, extra_hash in extra_admins)
        ):
            errors.append("PARRO_EXTRA_ADMINS")

    openai_key = values["OPENAI_API_KEY"]
    if openai_key is not None and not openai_key.strip():
        errors.append("OPENAI_API_KEY")
    livekit_key = values["LIVEKIT_API_KEY"]
    if livekit_key is not None and (
        livekit_key.casefold() == "devkey" or not _SAFE_LIVEKIT_CREDENTIAL.fullmatch(livekit_key)
    ):
        errors.append("LIVEKIT_API_KEY")
    livekit_secret = values["LIVEKIT_API_SECRET"]
    if livekit_secret is not None and (
        len(livekit_secret.encode("utf-8")) < 32
        or not _SAFE_LIVEKIT_CREDENTIAL.fullmatch(livekit_secret)
    ):
        errors.append("LIVEKIT_API_SECRET")

    if errors:
        raise ProductionConfigError(errors)

    assert all(value is not None for value in values.values())
    return ProductionConfig(
        app_domain=values["PARRO_APP_DOMAIN"],
        media_domain=values["PARRO_MEDIA_DOMAIN"],
        turn_domain=values["PARRO_TURN_DOMAIN"],
        public_url=_origin(values["PARRO_PUBLIC_URL"], "https", values["PARRO_APP_DOMAIN"]),
        livekit_public_url=_origin(values["PARRO_LIVEKIT_PUBLIC_URL"], "wss", values["PARRO_MEDIA_DOMAIN"]),
        public_ip=values["PARRO_PUBLIC_IP"],
        sqlite_volume=values["PARRO_SQLITE_VOLUME"],
        turn_cert_directory=values["PARRO_TURN_CERT_DIRECTORY"],
        acme_email=values["ACME_EMAIL"],
        admin_username=values["PARRO_ADMIN_USERNAME"],
        admin_password_hash=values["PARRO_ADMIN_PASSWORD_HASH"],
        openai_api_key=values["OPENAI_API_KEY"],
        livekit_api_key=values["LIVEKIT_API_KEY"],
        livekit_api_secret=values["LIVEKIT_API_SECRET"],
        http_port=port_values["PARRO_HTTP_PORT"],
        https_port=port_values["PARRO_HTTPS_PORT"],
        rtc_tcp_port=port_values["PARRO_RTC_TCP_PORT"],
        rtc_udp_port=port_values["PARRO_RTC_UDP_PORT"],
        turn_udp_port=port_values["PARRO_TURN_UDP_PORT"],
        turn_tls_port=port_values["PARRO_TURN_TLS_PORT"],
    )


def main() -> None:
    try:
        config = validate_environment(os.environ)
    except ProductionConfigError as error:
        print(error, file=sys.stderr)
        raise SystemExit(2) from None

    os.environ["PARRO_PUBLIC_URL"] = config.public_url
    os.environ["PARRO_LIVEKIT_PUBLIC_URL"] = config.livekit_public_url
    os.execvpe(
        "uvicorn",
        [
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
            "--workers",
            "1",
            "--proxy-headers",
            "--forwarded-allow-ips",
            "*",
            "--ws-max-size",
            "32768",
        ],
        os.environ,
    )


if __name__ == "__main__":
    main()
