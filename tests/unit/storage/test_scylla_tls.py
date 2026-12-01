"""Scylla TLS settings and client context (no server needed)."""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest
from pydantic import ValidationError

from crawler2.core.configuration import ScyllaSettings, Settings
from crawler2.storage.scylla.session import build_ssl_context


def test_plaintext_has_no_context() -> None:
    assert build_ssl_context(ScyllaSettings()) is None


def test_tls_context_always_verifies() -> None:
    context = build_ssl_context(ScyllaSettings(tls_enabled=True))
    assert context is not None
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_tls_options_without_tls_enabled_are_refused() -> None:
    with pytest.raises(ValidationError, match="tls_enabled"):
        ScyllaSettings(tls_ca_file=Path("/x/ca.pem"))


def test_client_cert_needs_its_key() -> None:
    with pytest.raises(ValidationError, match="go together"):
        ScyllaSettings(tls_enabled=True, tls_client_cert_file=Path("/x/c.pem"))


def test_missing_ca_file_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        build_ssl_context(ScyllaSettings(tls_enabled=True, tls_ca_file=tmp_path / "absent.pem"))


def _prod(**scylla: object) -> Settings:
    return Settings.model_validate(
        {
            "environment": "prod",
            "redis": {"password": "r" * 24},
            "minio": {"access_key": "svc-crawler2", "secret_key": "s" * 24},
            "scylla": {"username": "crawler2_app", "password": "p" * 24, **scylla},
        }
    )


def test_prod_refuses_plaintext_scylla_unless_acknowledged() -> None:
    with pytest.raises(ValidationError, match=r"scylla\.tls_enabled is false"):
        _prod()
    assert _prod(plaintext_acknowledged=True).scylla.tls_enabled is False
    assert _prod(tls_enabled=True).scylla.tls_enabled is True
